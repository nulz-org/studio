"""Toolkit-free unit tests for the offline ROM calibration engine (#223)."""

from __future__ import annotations

import ast
import json
import math
from pathlib import Path
import struct
import tempfile
import unittest
import zipfile

from nulz import settings as dashboard_settings
from nulz.rom import (
    AxisDef,
    BitDef,
    DefinitionManager,
    DefinitionSourceEntry,
    MirrorParityError,
    NativeJsonProvider,
    RomDefinition,
    RomDefinitionPack,
    RomFormatProvider,
    RomIdDef,
    RomRaiderXmlProvider,
    RomSession,
    ScalingDef,
    SwitchStateDef,
    TableDef,
    apply_pclink_math,
    compute_diff_summary,
    compute_view_matrix,
    copy_selection_tsv,
    default_format_registry,
    eval_scaling_expr,
    export_table_csv,
    extrapolate_horizontal,
    extrapolate_vertical,
    fill_selection,
    interpolate_2d,
    interpolate_axis,
    interpolate_horizontal,
    interpolate_vertical,
    load_definition_pack,
    nudge_selection,
    parse_pclink_expr,
    parse_romraider_xml,
    paste_selection_tsv,
    preview_pclink_math,
    smooth_selection,
)
from nulz.rom.checksums import (
    ChecksumRegistry,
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

    def can_handle(self, definition: RomDefinition) -> bool:
        return definition.checksum_layout is not None

    def verify(self, data: bytes, definition: RomDefinition):
        assert definition.checksum_layout is not None
        return verify_checksums(data, definition.checksum_layout)

    def recalculate(self, data: bytes, definition: RomDefinition) -> bytes:
        assert definition.checksum_layout is not None
        return recalculate_checksums(data, definition.checksum_layout)


def _subaru_checksum_registry() -> ChecksumRegistry:
    return ChecksumRegistry(
        (Subaru32BitDensoChecksumProvider(), Subaru16BitChecksumProvider())
    )


def _synthetic_json_pack_dict() -> dict:
    """Return a self-contained nulz-json definition pack covering all table types, mirrors, and checksums."""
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
                            "scaling": {"units": "%", "expression": "x", "to_raw": "x", "format": "0.0"},
                        },
                        "y_axis": {
                            "kind": "rom",
                            "name": "Engine Speed",
                            "address": 0x0050,
                            "storage_type": "uint8",
                            "endian": "big",
                            "length": 8,
                            "channel_key": "engine_rpm",
                            "scaling": {"units": "RPM", "expression": "x*50", "to_raw": "x/50", "format": "0"},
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
                        "scaling": {"units": "deg", "expression": "x", "to_raw": "x", "format": "0"},
                        "x_axis": {
                            "kind": "static",
                            "name": "Load",
                            "length": 4,
                            "static_values": [20.0, 40.0, 60.0, 80.0],
                            "scaling": {"units": "%", "expression": "x", "to_raw": "x", "format": "0"},
                        },
                        "y_axis": {
                            "kind": "static",
                            "name": "RPM",
                            "length": 4,
                            "static_values": [1000.0, 2000.0, 3000.0, 4000.0],
                            "scaling": {"units": "RPM", "expression": "x", "to_raw": "x", "format": "0"},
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
                        "scaling": {"units": "Nm", "expression": "x*0.5", "to_raw": "x*2", "format": "0.0"},
                        "x_axis": {
                            "kind": "rom",
                            "name": "Throttle",
                            "address": 0x0060,
                            "mirrors": [0x0070],
                            "storage_type": "uint16",
                            "endian": "big",
                            "length": 4,
                            "scaling": {"units": "%", "expression": "x*0.5", "to_raw": "x*2", "format": "0.0"},
                        },
                        "y_axis": {
                            "kind": "rom",
                            "name": "RPM",
                            "address": 0x0080,
                            "mirrors": [0x0090],
                            "storage_type": "uint16",
                            "endian": "big",
                            "length": 4,
                            "scaling": {"units": "RPM", "expression": "x", "to_raw": "x", "format": "0"},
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
                            "scaling": {"units": "degC", "expression": "x", "to_raw": "x", "format": "0"},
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
                        "scaling": {"units": "RPM", "expression": "x", "to_raw": "x", "format": "0"},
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
                        "scaling": {"units": "deg", "expression": "(x-128)*0.5", "to_raw": "x*2+128", "format": "0.0"},
                    }
                ],
            },
        ],
    }


def _build_synthetic_fixture(tmp_dir: Path) -> tuple[Path, Path, RomDefinitionPack, ChecksumRegistry]:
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


class RomDefinitionPackTest(unittest.TestCase):
    def test_rom_package_is_toolkit_free_and_xml_isolated(self):
        rom_dir = ROOT / "nulz/rom"
        always_forbidden = {"PySide6", "tkinter"}
        for path in sorted(rom_dir.glob("*.py")):
            forbidden = (
                always_forbidden
                if path.name == "romraider_xml.py"
                else (always_forbidden | {"xml"})
            )
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        self.assertNotIn(top, forbidden, f"{path.name} imports {top}")
                elif isinstance(node, ast.ImportFrom) and node.module:
                    top = node.module.split(".", 1)[0]
                    self.assertNotIn(top, forbidden, f"{path.name} imports {top}")

    def test_loads_json_pack_from_file_dir_and_zip(self):
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            pack_path, _rom_path, pack, _reg = _build_synthetic_fixture(td)
            self.assertEqual(pack.schema_version, 1)
            self.assertIn("SYNTH01", pack.rom_ids())
            self.assertIn("SYNTH02", pack.rom_ids())

            dir_pack = load_definition_pack(pack_path.parent)
            self.assertEqual(dir_pack.rom_ids(), pack.rom_ids())

            zip_path = td / "defs-test.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("defs/rom-defs.json", pack_path.read_bytes())
            zip_pack = load_definition_pack(zip_path)
            self.assertEqual(zip_pack.rom_ids(), pack.rom_ids())

    def test_synthetic_definition_carries_all_table_types_and_channel_bindings(self):
        with tempfile.TemporaryDirectory() as tmp:
            _pp, _rp, pack, _reg = _build_synthetic_fixture(Path(tmp))
            synth = pack.by_id("SYNTH01")
            self.assertIsNotNone(synth)
            assert synth is not None

            types = {tbl.type for tbl in synth.tables}
            self.assertTrue({"3D", "2D", "1D", "Switch", "BitwiseSwitch"} <= types)
            self.assertIsNotNone(synth.checksum_layout)
            self.assertEqual(synth.checksum_layout.key, "synth_dual_domain")

            tbl = synth.table_by_name("Main Timing Target")
            self.assertIsNotNone(tbl)
            assert tbl is not None
            self.assertEqual(tbl.type, "3D")
            self.assertEqual(tbl.rows, 8)
            self.assertEqual(tbl.cols, 8)
            self.assertIsNotNone(tbl.x_axis)
            self.assertIsNotNone(tbl.y_axis)
            self.assertEqual(tbl.x_axis.channel_key, "engine_load_pct")
            self.assertEqual(tbl.y_axis.channel_key, "engine_rpm")

    def test_scaling_expression_rejects_unsafe_ast(self):
        self.assertAlmostEqual(eval_scaling_expr("(x-128)*0.5", 140), 6.0)
        self.assertAlmostEqual(eval_scaling_expr("110-x", 90), 20.0)
        with self.assertRaises(ValueError):
            eval_scaling_expr("__import__('os').system('echo hi')", 1.0)


class RomSessionAndChecksumsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.pack_path, cls.synth_stock, cls.pack, cls.cs_registry = _build_synthetic_fixture(
            Path(cls._tmp.name)
        )

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_autodetect_edit_preserve_bytes_and_recalculate_checksums(self):
        session = RomSession.open_image(
            self.synth_stock, self.pack, checksum_registry=self.cs_registry
        )
        self.assertEqual(session.definition.rom_id.xmlid, "SYNTH01")
        self.assertEqual(session.warnings, [])
        initial_report = session.verify_checksums()
        self.assertIsNotNone(initial_report)
        assert initial_report is not None
        self.assertTrue(initial_report.valid)

        tbl = session.definition.table_by_name("Main Timing Target")
        assert tbl is not None
        orig_val = session.read_cell(tbl.id, 3, 4)
        changed = session.write_table_cells(tbl.id, {(3, 4): orig_val + 2.5})
        self.assertTrue(changed)
        self.assertAlmostEqual(session.read_cell(tbl.id, 3, 4), orig_val + 2.5)
        self.assertEqual(session.modified_cells(tbl.id), {(3, 4)})

        # Exported bytes must pass verify_checksums AND keep untouched bytes identical.
        exported = session.export_bytes(recalculate_checksums=True)
        layout = session.definition.checksum_layout
        assert layout is not None
        verified = verify_checksums(exported, layout)
        self.assertTrue(verified.valid)

        cs_offsets = set(range(0x03F0, 0x03F2)) | set(range(0x03F8, 0x0400))
        edited_offset = tbl.address + (3 * tbl.cols + 4) * tbl.element_width
        allowed_diff = cs_offsets | {edited_offset}
        actual_diff = {
            idx
            for idx, (a, b) in enumerate(zip(session.stock_bytes, exported))
            if a != b
        }
        self.assertTrue(actual_diff <= allowed_diff)
        self.assertIn(edited_offset, actual_diff)

        # Atomic file export round-trip.
        with tempfile.TemporaryDirectory() as tmp:
            out_path = session.export_file(Path(tmp) / "synth01-mod.bin")
            self.assertEqual(out_path.read_bytes(), exported)

    def test_bit_mask_preserves_unmasked_high_bit(self):
        session = RomSession.open_image(
            self.synth_stock, self.pack, checksum_registry=self.cs_registry
        )
        masked_tbl = next(
            (t for t in session.definition.tables if t.bit_mask is not None and t.is_3d),
            None,
        )
        self.assertIsNotNone(masked_tbl)
        assert masked_tbl is not None
        off = masked_tbl.address
        session.working[off] = 0x80 | (session.working[off] & 0x7F)
        before_high = session.working[off] & ~masked_tbl.bit_mask
        session.write_table_cells(masked_tbl.id, {(0, 0): 15.0})
        self.assertEqual(session.working[off] & ~masked_tbl.bit_mask, before_high)

    def test_switch_and_bitwise_switch_editing_and_undo(self):
        session = RomSession.open_image(
            self.synth_stock, self.pack, checksum_registry=self.cs_registry
        )
        sw = session.definition.table_by_name("Feature Switch")
        assert sw is not None
        orig_state, _ = session.read_switch_state(sw.id)
        self.assertEqual(orig_state, "Enabled (Stock)")
        session.write_switch_state(sw.id, "Disabled (Custom)")
        self.assertEqual(session.read_switch_state(sw.id)[0], "Disabled (Custom)")
        session.undo()
        self.assertEqual(session.read_switch_state(sw.id)[0], "Enabled (Stock)")

        bw = next(t for t in session.definition.tables if t.is_bitwise)
        first_bit = bw.bits[0].name
        orig_bits = session.read_bitwise_state(bw.id)
        session.write_bitwise_bit(bw.id, first_bit, not orig_bits[first_bit])
        self.assertEqual(
            session.read_bitwise_state(bw.id)[first_bit], not orig_bits[first_bit]
        )
        session.undo()
        self.assertEqual(session.read_bitwise_state(bw.id), orig_bits)

    def test_mismatch_warning_is_non_destructive(self):
        wrong_def = self.pack.by_id("SYNTH02")
        assert wrong_def is not None
        session = RomSession.open_image(
            self.synth_stock, self.pack, definition=wrong_def
        )
        self.assertTrue(session.warnings)
        self.assertIn("ROM ID mismatch", session.warnings[0])

    def test_undo_redo_short_term_and_reverts(self):
        session = RomSession.open_image(
            self.synth_stock, self.pack, checksum_registry=self.cs_registry
        )
        tbl = session.definition.table_by_name("Main Timing Target")
        assert tbl is not None
        v00 = session.read_cell(tbl.id, 0, 0)
        v01 = session.read_cell(tbl.id, 0, 1)

        session.write_table_cells(tbl.id, {(0, 0): v00 + 2.0})
        session.capture_short_term_baseline(tbl.id)
        session.write_table_cells(tbl.id, {(0, 1): v01 + 3.0})
        self.assertAlmostEqual(session.read_cell(tbl.id, 0, 1), v01 + 3.0)

        # Undo short term restores (0, 1) while keeping (0, 0) from before baseline capture.
        session.undo_short_term(tbl.id)
        self.assertAlmostEqual(session.read_cell(tbl.id, 0, 0), v00 + 2.0)
        self.assertAlmostEqual(session.read_cell(tbl.id, 0, 1), v01)

        # Undo / Redo round-trip.
        session.undo()
        self.assertAlmostEqual(session.read_cell(tbl.id, 0, 1), v01 + 3.0)
        session.redo()
        self.assertAlmostEqual(session.read_cell(tbl.id, 0, 1), v01)

        # Revert selection / table / all.
        session.write_table_cells(tbl.id, {(0, 1): v01 + 4.0})
        session.revert_selection(tbl.id, [(0, 1)])
        self.assertAlmostEqual(session.read_cell(tbl.id, 0, 1), v01)
        self.assertEqual(session.modified_cells(tbl.id), {(0, 0)})
        session.revert_all()
        self.assertEqual(session.total_modified_cells(), 0)


class RomOpsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.pack_path, cls.synth_stock, cls.pack, cls.cs_registry = _build_synthetic_fixture(
            Path(cls._tmp.name)
        )

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _session_and_3d(self):
        session = RomSession.open_image(
            self.synth_stock, self.pack, checksum_registry=self.cs_registry
        )
        tbl = session.definition.table_by_name("Main Timing Target")
        assert tbl is not None
        return session, tbl

    def test_pclink_math_expressions_and_scopes(self):
        self.assertEqual(parse_pclink_expr("12.5").op, "=")
        self.assertEqual(parse_pclink_expr("+2.5r").scope, "row")
        self.assertEqual(parse_pclink_expr("*1.05t").scope, "table")
        self.assertEqual(parse_pclink_expr("-5%").op, "%")
        self.assertAlmostEqual(parse_pclink_expr("-5%").evaluate(100.0), 95.0)
        self.assertAlmostEqual(parse_pclink_expr("%10").evaluate(50.0), 55.0)
        with self.assertRaises(ZeroDivisionError):
            parse_pclink_expr("/0")

        session, tbl = self._session_and_3d()
        fill_selection(session, tbl.id, [(r, c) for r in range(4) for c in range(4)], 10.0)
        preview = preview_pclink_math(session, tbl.id, [(1, 1)], "+2.5r")
        self.assertEqual(len(preview), tbl.cols)
        self.assertAlmostEqual(preview[(1, 1)][1], 12.5)
        # Preview must not mutate.
        self.assertAlmostEqual(session.read_cell(tbl.id, 1, 1), 10.0)

        applied = apply_pclink_math(session, tbl.id, [(1, 1)], "+2.5r")
        self.assertEqual(applied, tbl.cols)
        self.assertAlmostEqual(session.read_cell(tbl.id, 1, 0), 12.5)
        self.assertAlmostEqual(session.read_cell(tbl.id, 1, 3), 12.5)

        nudge_selection(session, tbl.id, [(0, 0)], steps=2, coarse=False)
        self.assertAlmostEqual(session.read_cell(tbl.id, 0, 0), 11.0)

    def test_interpolation_extrapolation_smoothing_and_axis_interp(self):
        session, tbl = self._session_and_3d()
        # Write evenly spaced X-axis points for exact linear verification.
        session.write_axis_values(tbl.id, "x", {c: float(c * 10) for c in range(5)})
        session.write_axis_values(tbl.id, "y", {r: float(r * 100) for r in range(5)})
        # Horizontal interpolation: (0,0)=0, (0,4)=20 -> (0,2)=10.
        session.write_table_cells(tbl.id, {(0, 0): 0.0, (0, 4): 20.0})
        interpolate_horizontal(session, tbl.id, [(0, c) for c in range(5)])
        self.assertAlmostEqual(session.read_cell(tbl.id, 0, 2), 10.0, places=1)

        # Vertical interpolation: (0,0)=0, (4,0)=20 -> (2,0)=10.
        session.write_table_cells(tbl.id, {(0, 0): 0.0, (4, 0): 20.0})
        interpolate_vertical(session, tbl.id, [(r, 0) for r in range(5)])
        self.assertAlmostEqual(session.read_cell(tbl.id, 2, 0), 10.0, places=1)

        # 2D bilinear interpolation.
        session.write_table_cells(
            tbl.id, {(0, 0): 0.0, (0, 4): 20.0, (4, 0): 10.0, (4, 4): 30.0}
        )
        interpolate_2d(
            session, tbl.id, [(r, c) for r in range(5) for c in range(5)]
        )
        self.assertAlmostEqual(session.read_cell(tbl.id, 2, 2), 15.0, places=1)

        # Horizontal & vertical extrapolation.
        session.write_table_cells(tbl.id, {(1, 0): 2.0, (1, 1): 4.0})
        extrapolate_horizontal(session, tbl.id, [(1, c) for c in range(4)])
        self.assertAlmostEqual(session.read_cell(tbl.id, 1, 3), 8.0, places=1)

        session.write_table_cells(tbl.id, {(0, 1): 2.0, (1, 1): 4.0})
        extrapolate_vertical(session, tbl.id, [(r, 1) for r in range(4)])
        self.assertAlmostEqual(session.read_cell(tbl.id, 3, 1), 8.0, places=1)

        # 3x3 weighted smooth reduces a center spike.
        fill_selection(session, tbl.id, [(r, c) for r in range(3) for c in range(3)], 10.0)
        session.write_table_cells(tbl.id, {(1, 1): 26.0})
        smooth_selection(session, tbl.id, [(1, 1)])
        # (4*26 + 12*10) / 16 = 224/16 = 14.0
        self.assertAlmostEqual(session.read_cell(tbl.id, 1, 1), 14.0, places=1)

        # Axis interpolation.
        session.write_axis_values(tbl.id, "x", {0: 10.0, 4: 50.0})
        interpolate_axis(session, tbl.id, "x", [0, 1, 2, 3, 4])
        x_vals = session.read_axis_values(tbl.id, "x")
        self.assertAlmostEqual(float(x_vals[2]), 30.0, delta=1.0)

    def test_tsv_clipboard_csv_export_and_diff_summary(self):
        session, tbl = self._session_and_3d()
        session.write_table_cells(
            tbl.id, {(0, 0): 5.0, (0, 1): 6.5, (1, 0): 7.0, (1, 1): 8.5}
        )
        tsv = copy_selection_tsv(session, tbl.id, [(0, 0), (0, 1), (1, 0), (1, 1)])
        self.assertEqual(tsv, "5.0\t6.5\n7.0\t8.5")

        pasted = paste_selection_tsv(session, tbl.id, (2, 2), tsv)
        self.assertEqual(pasted, 4)
        self.assertAlmostEqual(session.read_cell(tbl.id, 3, 3), 8.5)

        csv_text = export_table_csv(session, tbl.id)
        self.assertIn("Engine Load", csv_text)
        self.assertGreaterEqual(len(csv_text.splitlines()), tbl.rows + 1)

        # View modes & diff summary against stock and compare.
        session.load_compare(self.synth_stock)
        delta_mat = compute_view_matrix(session, tbl.id, "delta")
        stock_00 = session.read_cell(tbl.id, 0, 0, source="stock")
        self.assertAlmostEqual(delta_mat[0][0], 5.0 - stock_00)

        pct_mat = compute_view_matrix(session, tbl.id, "pct_diff")
        self.assertEqual(len(pct_mat), tbl.rows)

        summary = compute_diff_summary(session, against="stock")
        self.assertTrue(any(item.table_id == tbl.id and item.changed_cells > 0 for item in summary))


class SynchronizedMirrorsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.pack_path, cls.synth_stock, cls.pack, cls.cs_registry = _build_synthetic_fixture(
            Path(cls._tmp.name)
        )

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_synthetic_rom_loads_synchronized_mirror_definitions(self):
        synth = self.pack.by_id("SYNTH01")
        assert synth is not None
        mir = synth.table_by_name("Mirrored Torque Map")
        assert mir is not None
        self.assertEqual(mir.address, 0x0200)
        self.assertEqual(mir.mirrors, (0x0240,))
        self.assertEqual(mir.all_addresses, (0x0200, 0x0240))
        self.assertTrue(mir.has_mirrors)
        self.assertEqual(mir.copy_count, 2)
        self.assertIsNotNone(mir.x_axis)
        self.assertIsNotNone(mir.y_axis)
        assert mir.x_axis is not None and mir.y_axis is not None
        self.assertEqual(mir.x_axis.mirrors, (0x0070,))
        self.assertEqual(mir.y_axis.mirrors, (0x0090,))

    def test_atomic_mirrored_table_and_axis_edits_undo_redo_and_export(self):
        session = RomSession.open_image(
            self.synth_stock, self.pack, checksum_registry=self.cs_registry
        )
        self.assertEqual(session.check_mirror_parity(), [])

        mir = session.definition.table_by_name("Mirrored Torque Map")
        assert mir is not None
        mirror_addr = mir.mirrors[0]
        byte_len = mir.byte_length

        # Cell edit atomically updates primary and validation copy in ONE transaction.
        before = session.read_cell(mir.id, 2, 2)
        depth_before = session.undo_depth
        changed = apply_pclink_math(session, mir.id, [(2, 2), (2, 3)], "+12.5")
        self.assertEqual(changed, 2)
        self.assertEqual(session.undo_depth, depth_before + 1)
        self.assertEqual(
            session.working[mir.address : mir.address + byte_len],
            session.working[mirror_addr : mirror_addr + byte_len],
        )
        self.assertAlmostEqual(session.read_cell(mir.id, 2, 2), before + 12.5, places=1)
        self.assertEqual(session.check_mirror_parity(), [])

        # Single undo restores BOTH primary and mirror copies.
        session.undo()
        self.assertEqual(
            session.working[mir.address : mir.address + byte_len],
            session.stock_bytes[mir.address : mir.address + byte_len],
        )
        self.assertEqual(
            session.working[mirror_addr : mirror_addr + byte_len],
            session.stock_bytes[mirror_addr : mirror_addr + byte_len],
        )

        # Redo reapplies BOTH primary and mirror copies.
        session.redo()
        self.assertEqual(
            session.working[mir.address : mir.address + byte_len],
            session.working[mirror_addr : mirror_addr + byte_len],
        )

        # Axis edit atomically updates primary and mirror axis breakpoints.
        assert mir.x_axis is not None and mir.x_axis.address is not None
        ax_pri = mir.x_axis.address
        ax_mir = mir.x_axis.mirrors[0]
        ax_len = mir.x_axis.byte_length
        orig_x = session.read_axis_values(mir.id, "x")
        session.write_axis_values(mir.id, "x", {1: float(orig_x[1]) + 2.0})
        self.assertEqual(
            session.working[ax_pri : ax_pri + ax_len],
            session.working[ax_mir : ax_mir + ax_len],
        )
        self.assertEqual(session.check_mirror_parity(), [])

        # Export succeeds with valid checksums and identical mirror bytes.
        exported = session.export_bytes(recalculate_checksums=True)
        assert session.definition.checksum_layout is not None
        self.assertTrue(verify_checksums(exported, session.definition.checksum_layout).valid)
        self.assertEqual(
            exported[mir.address : mir.address + byte_len],
            exported[mirror_addr : mirror_addr + byte_len],
        )
        self.assertEqual(
            exported[ax_pri : ax_pri + ax_len],
            exported[ax_mir : ax_mir + ax_len],
        )

    def test_diverged_mirror_detection_on_load_export_refusal_and_resync(self):
        stock = bytearray(self.synth_stock.read_bytes())
        synth = self.pack.by_id("SYNTH01")
        assert synth is not None
        mir = synth.table_by_name("Mirrored Torque Map")
        assert mir is not None
        corrupt_offset = mir.mirrors[0] + 4
        stock[corrupt_offset] ^= 0xFF

        with tempfile.TemporaryDirectory() as tmp:
            bad_path = Path(tmp) / "synth01-diverged.bin"
            bad_path.write_bytes(bytes(stock))
            session = RomSession.open_image(
                bad_path, self.pack, checksum_registry=self.cs_registry
            )

        self.assertTrue(any("Mirrored copy mismatch" in w for w in session.warnings))
        mismatches = session.check_mirror_parity()
        self.assertEqual(len(mismatches), 1)
        self.assertEqual(mismatches[0].table_id, mir.id)
        self.assertEqual(mismatches[0].target, "table")
        self.assertEqual(mismatches[0].mirror_address, mir.mirrors[0])
        self.assertEqual(mismatches[0].differing_bytes, 1)

        # Export refuses to write while mirrors are out of sync.
        with self.assertRaises(MirrorParityError):
            session.export_bytes(recalculate_checksums=True)

        # Resync repairs parity in one undoable transaction, then export succeeds.
        synced = session.resync_mirrors()
        self.assertEqual(synced, 1)
        self.assertEqual(session.check_mirror_parity(), [])
        self.assertTrue(session.is_table_modified(mir.id))
        exported = session.export_bytes(recalculate_checksums=True)
        assert session.definition.checksum_layout is not None
        self.assertTrue(verify_checksums(exported, session.definition.checksum_layout).valid)

        # Undo restores the diverged byte; redo restores parity.
        session.undo()
        self.assertEqual(len(session.check_mirror_parity()), 1)
        session.redo()
        self.assertEqual(session.check_mirror_parity(), [])

    def test_synthetic_multi_copy_scalar_switch_and_bitwise_mirrors(self):
        scalar = TableDef(
            id="0x0010:Mirrored Scalar",
            type="1D",
            name="Mirrored Scalar",
            category="General",
            description="",
            address=0x10,
            storage_type="uint16",
            endian="big",
            size_x=1,
            size_y=1,
            scaling=ScalingDef("RPM", "x*10", "x/10"),
            mirrors=(0x20, 0x30),
        )
        switch = TableDef(
            id="0x0040:Mirrored Switch",
            type="Switch",
            name="Mirrored Switch",
            category="General",
            description="",
            address=0x40,
            storage_type="uint8",
            endian="big",
            size_x=2,
            size_y=1,
            states=(
                SwitchStateDef("Off", b"\x00\x00"),
                SwitchStateDef("On", b"\x01\x02"),
            ),
            mirrors=(0x50, 0x60),
        )
        bitwise = TableDef(
            id="0x0070:Mirrored Bits",
            type="BitwiseSwitch",
            name="Mirrored Bits",
            category="General",
            description="",
            address=0x70,
            storage_type="uint8",
            endian="big",
            size_x=1,
            size_y=1,
            bits=(BitDef("Enable", 2),),
            mirrors=(0x74, 0x78),
        )
        rom_def = RomDefinition(
            rom_id=RomIdDef("SYNTH", 0, "SY", file_size=0x100),
            checksum_layout=None,
            tables=(scalar, switch, bitwise),
        )
        buf = bytearray(0x100)
        buf[0:2] = b"SY"
        session = RomSession(rom_def, bytes(buf))
        self.assertEqual(session.check_mirror_parity(), [])

        session.write_table_cells(scalar.id, {(0, 0): 1250.0})
        for addr in (0x10, 0x20, 0x30):
            self.assertEqual(session.working[addr : addr + 2], (125).to_bytes(2, "big"))

        session.write_switch_state(switch.id, "On")
        for addr in (0x40, 0x50, 0x60):
            self.assertEqual(session.working[addr : addr + 2], b"\x01\x02")

        session.write_bitwise_bit(bitwise.id, "Enable", True)
        for addr in (0x70, 0x74, 0x78):
            self.assertEqual(session.working[addr], 0x04)

        self.assertEqual(session.check_mirror_parity(), [])
        session.revert_table(scalar.id)
        for addr in (0x10, 0x20, 0x30):
            self.assertEqual(session.working[addr : addr + 2], b"\x00\x00")


class SafeJepScalingEvaluatorTest(unittest.TestCase):
    def test_jep_power_bitwise_and_math_functions(self):
        # JEP '^' exponentiation with mathematical precedence (higher than + and right-associative).
        self.assertAlmostEqual(eval_scaling_expr("2 + 3^2", 0), 11.0)
        self.assertAlmostEqual(eval_scaling_expr("x^2 + 1", 3), 10.0)
        self.assertAlmostEqual(eval_scaling_expr("2^3^2", 0), 512.0)
        self.assertAlmostEqual(eval_scaling_expr("10^(x/100)", 200), 100.0)

        # Bitwise operators on float x inputs (matching RomRaider integer semantics).
        self.assertAlmostEqual(eval_scaling_expr("x & 0x7F", 0xFF), 127.0)
        self.assertAlmostEqual(eval_scaling_expr("(x >> 4) & 0x0F", 0xAB), 10.0)
        self.assertAlmostEqual(eval_scaling_expr("(x << 2) | 1", 5), 21.0)
        self.assertAlmostEqual(eval_scaling_expr("~x & 0xFF", 0x0F), 0xF0)
        self.assertAlmostEqual(eval_scaling_expr("xor(x, 0xFF)", 0x0F), 0xF0)
        self.assertAlmostEqual(eval_scaling_expr("bitand(x, 0x3C)", 0xFF), 0x3C)
        self.assertAlmostEqual(eval_scaling_expr("bitor(x, 0x80)", 0x05), 0x85)

        # Math functions, uppercase X, and constants.
        self.assertAlmostEqual(eval_scaling_expr("abs(X - 10)", 3), 7.0)
        self.assertAlmostEqual(eval_scaling_expr("min(x, 100)", 150), 100.0)
        self.assertAlmostEqual(eval_scaling_expr("max(0, x, 50)", 20), 50.0)
        self.assertAlmostEqual(eval_scaling_expr("floor(x / 3)", 10), 3.0)
        self.assertAlmostEqual(eval_scaling_expr("ceil(x / 3)", 10), 4.0)
        self.assertAlmostEqual(eval_scaling_expr("sqrt(x)", 16), 4.0)
        self.assertAlmostEqual(eval_scaling_expr("pow(x, 3)", 2), 8.0)
        self.assertAlmostEqual(eval_scaling_expr("log10(x)", 1000), 3.0)
        self.assertAlmostEqual(eval_scaling_expr("ln(e)", 0), 1.0)
        self.assertAlmostEqual(eval_scaling_expr("sin(pi / 2)", 0), 1.0)

        # 1/x formula must not crash fine_step() at x=0; DecimalFormat variants parse cleanly.
        inv_sc = ScalingDef("RPM", "1000000/x", "1000000/x", format="0.00%")
        self.assertEqual(inv_sc.decimals(), 2)
        self.assertGreater(inv_sc.fine_step(), 0.0)
        hex_sc = ScalingDef("hex", "x", "x", format="hex")
        self.assertEqual(hex_sc.format_value(0xAB), "0xAB")

    def test_rejects_injection_and_dos_expressions(self):
        bad_exprs = [
            "__import__('os').system('echo hi')",
            "(lambda: 1)()",
            "x.__class__.__mro__",
            "[i for i in range(10)]",
            "abs.__globals__",
            "open('/etc/passwd')",
            "'hello'",
            "True",
            "None",
            "__op_pow(2, 3)",
            "min(x)",
            "abs(x, 1)",
            "abs(v=x)",
            "2^10000",
            "9^9^9",
            "1 << 100000",
            "1 >> -1",
            "(-2)^0.5",
            "x + " * 140 + "1",
            "unknown_var + 1",
        ]
        for expr in bad_exprs:
            with self.subTest(expr=expr[:40]):
                with self.assertRaises((ValueError, OverflowError)):
                    eval_scaling_expr(expr, 5.0)


_SUBARU_STYLE_MULTI_XML = """<?xml version="1.0" encoding="UTF-8"?>
<roms>
  <scalingbase name="TempC" units="degC" expression="x-40" to_byte="x+40" format="0.0" fineincrement="1" coarseincrement="5"/>
  <scalingbase name="TempF" units="degF" expression="(x-40)*1.8+32" to_byte="(x-32)/1.8+40" format="0.0" fineincrement="1" coarseincrement="5"/>
  <scalingbase name="BoostFloat" units="bar" expression="x" to_byte="x" format="0.000" storagetype="float" endian="big" fineincrement="0.01" coarseincrement="0.05"/>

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
    <table name="Little Endian Float Scalar" type="1D" category="Custom//Scalars"
           storageaddress="0x00C0" storagetype="float" endian="little" userlevel="3">
      <scaling units="Nm" expression="x*2" to_byte="x/2" format="0.00"/>
    </table>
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
    <table name="Coolant Comp" type="2D" category="Fuel//Warmup" storagetype="uint8" sizey="4" flipy="true" userlevel="4">
      <scaling name="TempC"/>
      <scaling name="TempF"/>
      <table type="Y Axis" name="Coolant Temp" storagetype="uint8" sizey="4">
        <scaling name="TempC"/>
        <scaling name="TempF"/>
      </table>
    </table>
    <table name="DTC P0420" type="Switch" category="Diagnostics//DTC" storagetype="bloblist" userlevel="5">
      <state name="Enabled" data="01 02 03 04"/>
      <state name="Disabled" data="00 00 00 00"/>
    </table>
    <table name="Raw Flag Byte" type="1D" category="Diagnostics//Flags" storagetype="hex" userlevel="5">
      <scaling units="hex" expression="x" to_byte="x" format="hex"/>
    </table>
    <table name="Unimplemented Base Table" type="1D" category="Fuel" storagetype="uint8">
      <scaling units="raw" expression="x" to_byte="x" format="0"/>
    </table>
  </rom>
</roms>
"""


class RomRaiderXmlProviderTest(unittest.TestCase):
    def test_provider_protocol_and_xml_json_parity(self):
        reg = default_format_registry()
        xml_provider = reg.get("romraider-xml")
        json_provider = reg.get("nulz-json")
        self.assertIsInstance(xml_provider, RomFormatProvider)
        self.assertIsInstance(json_provider, RomFormatProvider)
        self.assertIsInstance(xml_provider, RomRaiderXmlProvider)
        self.assertIsInstance(json_provider, NativeJsonProvider)

        synth_xml = """<?xml version="1.0" encoding="UTF-8"?>
<roms>
  <rom>
    <romid>
      <xmlid>SYNTH01</xmlid>
      <internalidaddress>0010</internalidaddress>
      <internalidstring>SYNTH01</internalidstring>
      <ecuid>SYNTH01</ecuid>
      <filesize>1024</filesize>
      <endian>big</endian>
    </romid>
    <table name="Main Timing Target" category="Ignition" type="3D" userlevel="1"
           storagetype="uint8" storageaddress="0x0100" sizex="8" sizey="8">
      <scaling units="deg" expression="(x-128)*0.5" to_byte="x*2+128" format="0.0"/>
      <table type="X Axis" name="Engine Load" storagetype="uint8" storageaddress="0x0040" sizex="8">
        <scaling units="%" expression="x" to_byte="x" format="0.0"/>
      </table>
      <table type="Y Axis" name="Engine Speed" storagetype="uint8" storageaddress="0x0050" sizey="8">
        <scaling units="RPM" expression="x*50" to_byte="x/50" format="0"/>
      </table>
    </table>
    <table name="Masked Knock Map" category="Ignition" type="3D"
           storagetype="uint8" storageaddress="0x0180" sizex="4" sizey="4" mask="7F">
      <scaling units="deg" expression="x" to_byte="x" format="0"/>
      <table type="Static X Axis" name="Load" sizex="4">
        <data>20</data><data>40</data><data>60</data><data>80</data>
      </table>
      <table type="Static Y Axis" name="RPM" sizey="4">
        <data>1000</data><data>2000</data><data>3000</data><data>4000</data>
      </table>
    </table>
    <table name="Feature Switch" category="Switches" type="Switch" userlevel="5"
           storageaddress="0x02A0" sizey="2">
      <state name="Enabled (Stock)" data="00 01"/>
      <state name="Disabled (Custom)" data="FF FF"/>
    </table>
    <table name="Map Flags" category="Switches" type="BitwiseSwitch" userlevel="5"
           storagetype="uint8" storageaddress="0x02B0">
      <bit position="0" name="Flag 0"/>
      <bit position="1" name="Flag 1"/>
      <bit position="2" name="Flag 2"/>
    </table>
  </rom>
</roms>
"""
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            _pack_path, stock_path, json_pack, _cs_reg = _build_synthetic_fixture(td)
            xml_path = td / "SYNTH01.xml"
            xml_path.write_text(synth_xml, encoding="utf-8")

            xml_pack = load_definition_pack(xml_path)
            self.assertEqual(xml_pack.rom_ids(), ("SYNTH01",))

            xml_session = RomSession.open_image(stock_path, xml_pack)
            json_session = RomSession.open_image(stock_path, json_pack)

            # Cross-check 3D map values, axis breakpoints, and userlevel parity.
            xml_tbl = xml_session.definition.table_by_name("Main Timing Target")
            json_tbl = json_session.definition.table_by_name("Main Timing Target")
            assert xml_tbl is not None and json_tbl is not None
            self.assertEqual(xml_tbl.category, "Ignition")
            self.assertEqual(xml_tbl.userlevel, 1)
            self.assertEqual(
                xml_session.read_table_matrix(xml_tbl.id),
                json_session.read_table_matrix(json_tbl.id),
            )
            self.assertEqual(
                xml_session.read_axis_values(xml_tbl.id, "x"),
                json_session.read_axis_values(json_tbl.id, "x"),
            )
            self.assertEqual(
                xml_session.read_axis_values(xml_tbl.id, "y"),
                json_session.read_axis_values(json_tbl.id, "y"),
            )

            # Verify Switch and BitwiseSwitch userlevel=5 parity.
            sw = xml_session.definition.table_by_name("Feature Switch")
            assert sw is not None
            self.assertEqual(sw.userlevel, 5)
            self.assertEqual(xml_session.read_switch_state(sw.id)[0], "Enabled (Stock)")

            bw = xml_session.definition.table_by_name("Map Flags")
            assert bw is not None
            self.assertEqual(bw.userlevel, 5)
            self.assertEqual(len(bw.bits or ()), 3)

            # Verify hex mask="7F" (no 0x prefix in RomRaider XML) parses as 0x7F.
            masks = {t.bit_mask for t in xml_session.definition.tables if t.bit_mask is not None}
            self.assertIn(0x7F, masks)

    def test_multilevel_inheritance_float_geometry_bloblist_hex_and_multi_scaling(self):
        pack = parse_romraider_xml(_SUBARU_STYLE_MULTI_XML)
        # Abstract bases (ROOTBASE, MIDBASE) must not appear as matchable concrete ROMs.
        self.assertEqual(pack.rom_ids(), ("SUBTEST01",))
        rom_def = pack.by_id("SUBTEST01")
        assert rom_def is not None
        self.assertEqual(rom_def.rom_id.make, "Subaru")
        self.assertEqual(rom_def.rom_id.year, "2008")
        self.assertEqual(rom_def.rom_id.checksum_module, "subarudbw")
        self.assertEqual(len(rom_def.xml_checksums), 1)
        # Base table without storageaddress must be skipped.
        self.assertIsNone(rom_def.table_by_name("Unimplemented Base Table"))

        # Build a 512-byte synthetic ROM matching SUBTEST01 at 0x0008.
        buf = bytearray(512)
        buf[0x0008 : 0x0008 + 9] = b"SUBTEST01"
        # X axis (3 big-endian floats at 0x20): raw storage [10.0, 50.0, 100.0]
        struct.pack_into(">3f", buf, 0x0020, 10.0, 50.0, 100.0)
        # Y axis (2 big-endian floats at 0x30): raw storage [2000.0, 6000.0]
        struct.pack_into(">2f", buf, 0x0030, 2000.0, 6000.0)
        # Target Boost 3D (size_x=3, size_y=2, swapxy=True, flipx=True, flipy=True):
        # Storage is column-major (3 cols of 2 rows):
        # sc=0: (sr=0 -> 1.0, sr=1 -> 2.0)
        # sc=1: (sr=0 -> 3.0, sr=1 -> 4.0)
        # sc=2: (sr=0 -> 5.0, sr=1 -> 6.0)
        struct.pack_into(">6f", buf, 0x0040, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0)
        # Coolant Comp 2D (sizey=4, flipy=True -> normalized to 1x4 flip_x=True):
        # Axis raw bytes at 0x70: [40, 60, 80, 100] -> degC [0, 20, 40, 60]
        buf[0x0070:0x0074] = bytes([40, 60, 80, 100])
        # Table raw bytes at 0x80: [50, 70, 90, 110] -> degC [10, 30, 50, 70]
        buf[0x0080:0x0084] = bytes([50, 70, 90, 110])
        # DTC P0420 bloblist (4 bytes at 0xA0)
        buf[0x00A0:0x00A4] = b"\x01\x02\x03\x04"
        # Raw Flag Byte hex (1 byte at 0xB0)
        buf[0x00B0] = 0x5A
        # Little-endian float scalar at 0xC0: raw 12.5 -> eng 25.0 Nm
        struct.pack_into("<f", buf, 0x00C0, 12.5)

        self.assertTrue(rom_def.match_image(buf))
        session = RomSession(rom_def, bytes(buf))

        # 1) 3D float table with swapxy + flipx + flipy:
        # Logical row 0 is sr=1 (6000 RPM); logical col 0 is sc=2 (100% throttle).
        # So logical matrix must be:
        #   row 0 (sr=1): [sc=2: 6.0, sc=1: 4.0, sc=0: 2.0]
        #   row 1 (sr=0): [sc=2: 5.0, sc=1: 3.0, sc=0: 1.0]
        boost = rom_def.table_by_name("Target Boost")
        assert boost is not None
        self.assertEqual(boost.storage_type, "float")
        self.assertEqual(boost.userlevel, 2)
        self.assertEqual(len(boost.available_scalings), 2)
        self.assertEqual(session.read_axis_values(boost.id, "x"), [100.0, 50.0, 10.0])
        self.assertEqual(session.read_axis_values(boost.id, "y"), [6000.0, 2000.0])
        mat = session.read_table_matrix(boost.id)
        self.assertEqual(mat, [[6.0, 4.0, 2.0], [5.0, 3.0, 1.0]])

        # Edit logical (0, 0) (which maps to sc=2, sr=1 -> linear index 5 -> offset 0x40 + 20).
        session.write_table_cells(boost.id, {(0, 0): 1.25})
        self.assertAlmostEqual(struct.unpack_from(">f", session.working, 0x0040 + 20)[0], 1.25, places=5)
        self.assertEqual(session.modified_cells(boost.id), {(0, 0)})
        session.undo()
        self.assertEqual(session.modified_cells(boost.id), set())

        # Switch Boost table from bar to PSI, read, write in PSI, switch back to bar.
        session.set_table_scaling(boost.id, "PSI")
        self.assertAlmostEqual(session.read_cell(boost.id, 1, 2), 14.50377, places=3)
        session.write_table_cells(boost.id, {(1, 2): 29.00754})
        session.set_table_scaling(boost.id, 0)  # back to bar
        self.assertAlmostEqual(session.read_cell(boost.id, 1, 2), 2.0, places=4)
        session.set_table_scaling(boost.id, "raw")
        self.assertAlmostEqual(session.read_cell(boost.id, 1, 2), 2.0, places=4)

        # Edit flipped X axis logical index 0 (maps to storage index 2 -> offset 0x20 + 8).
        session.write_axis_values(boost.id, "x", {0: 95.0})
        self.assertAlmostEqual(struct.unpack_from(">f", session.working, 0x0028)[0], 95.0, places=4)
        self.assertEqual(session.read_axis_values(boost.id, "x")[0], 95.0)

        # 2) 2D table with flipy normalized to flipx + Metric/Imperial scaling switch on table & axis.
        comp = rom_def.table_by_name("Coolant Comp")
        assert comp is not None
        self.assertEqual(comp.userlevel, 4)
        self.assertEqual(session.read_axis_values(comp.id, "x"), [60.0, 40.0, 20.0, 0.0])
        self.assertEqual(session.read_table_matrix(comp.id), [[70.0, 50.0, 30.0, 10.0]])
        session.set_table_scaling(comp.id, "degF")
        session.set_axis_scaling(comp.id, "x", "degF")
        self.assertAlmostEqual(session.read_cell(comp.id, 0, 3), 50.0, places=2)  # 10 C = 50 F
        self.assertAlmostEqual(float(session.read_axis_values(comp.id, "x")[3]), 32.0, places=2)  # 0 C = 32 F
        session.write_table_cells(comp.id, {(0, 3): 68.0})  # 68 F = 20 C -> raw 60
        self.assertEqual(session.working[0x0080], 60)
        csv_text = export_table_csv(session, comp.id)
        self.assertIn("68.0", csv_text)

        # 3) bloblist Switch round-trip.
        dtc = rom_def.table_by_name("DTC P0420")
        assert dtc is not None
        self.assertEqual(dtc.storage_type, "bloblist")
        self.assertEqual(dtc.byte_length, 4)
        self.assertEqual(session.read_switch_state(dtc.id)[0], "Enabled")
        session.write_switch_state(dtc.id, "Disabled")
        self.assertEqual(session.working[0x00A0:0x00A4], b"\x00\x00\x00\x00")
        session.undo()
        self.assertEqual(session.read_switch_state(dtc.id)[0], "Enabled")

        # 4) hex storage round-trip.
        flag = rom_def.table_by_name("Raw Flag Byte")
        assert flag is not None
        self.assertEqual(flag.storage_type, "hex")
        self.assertEqual(session.read_cell_raw(flag.id, 0, 0), 0x5A)
        session.write_table_cells(flag.id, {(0, 0): 0xA5})
        self.assertEqual(session.working[0x00B0], 0xA5)

        # 5) Little-endian float scalar round-trip.
        le_tbl = rom_def.table_by_name("Little Endian Float Scalar")
        assert le_tbl is not None
        self.assertEqual(le_tbl.endian, "little")
        self.assertAlmostEqual(session.read_cell(le_tbl.id, 0, 0), 25.0, places=4)
        session.write_table_cells(le_tbl.id, {(0, 0): 30.5})
        self.assertAlmostEqual(struct.unpack_from("<f", session.working, 0x00C0)[0], 15.25, places=4)
        with self.assertRaises(ValueError):
            session.write_table_cells(le_tbl.id, {(0, 0): float("nan")})

    def test_geometry_bijection_all_eight_flag_combinations_and_float_nan_unmodified(self):
        for swap_xy in (False, True):
            for flip_x in (False, True):
                for flip_y in (False, True):
                    tbl = TableDef(
                        id="0x10:Geom",
                        type="3D",
                        name="Geom",
                        category="Test",
                        description="",
                        address=0x10,
                        storage_type="float",
                        endian="big",
                        size_x=4,
                        size_y=3,
                        swap_xy=swap_xy,
                        flip_x=flip_x,
                        flip_y=flip_y,
                    )
                    seen_linear: set[int] = set()
                    for r in range(3):
                        for c in range(4):
                            lin = tbl.storage_index(r, c)
                            self.assertNotIn(lin, seen_linear)
                            seen_linear.add(lin)
                            self.assertEqual(tbl.logical_coords(lin), (r, c))
                    self.assertEqual(seen_linear, set(range(12)))

        # Verify untouched IEEE-754 NaN cell is never falsely reported as modified.
        tbl_nan = TableDef(
            id="0x10:NanTbl",
            type="2D",
            name="NanTbl",
            category="Test",
            description="",
            address=0x10,
            storage_type="float",
            endian="big",
            size_x=2,
            size_y=1,
        )
        rom_def = RomDefinition(
            rom_id=RomIdDef("NANTEST", 0, "NT", file_size=64),
            checksum_layout=None,
            tables=(tbl_nan,),
        )
        buf = bytearray(64)
        buf[0:2] = b"NT"
        struct.pack_into(">2f", buf, 0x10, float("nan"), 5.0)
        session = RomSession(rom_def, bytes(buf))
        self.assertEqual(session.modified_cells(tbl_nan.id), set())
        session.write_table_cells(tbl_nan.id, {(0, 1): 7.5})
        self.assertEqual(session.modified_cells(tbl_nan.id), {(0, 1)})
        self.assertTrue(math.isnan(session.read_cell(tbl_nan.id, 0, 0)))

    def test_xml_rejects_cycles_unknown_base_and_doctype(self):
        cyclic = """<roms>
          <rom base="B"><romid><xmlid>A</xmlid></romid></rom>
          <rom base="A"><romid><xmlid>B</xmlid></romid></rom>
        </roms>"""
        with self.assertRaises(ValueError):
            parse_romraider_xml(cyclic)

        missing_base = """<roms>
          <rom base="DOES_NOT_EXIST"><romid><xmlid>A</xmlid><internalidaddress>0</internalidaddress><internalidstring>A</internalidstring></romid></rom>
        </roms>"""
        with self.assertRaises(ValueError):
            parse_romraider_xml(missing_base)

        xxe = """<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "boom">]><roms/>"""
        with self.assertRaises(ValueError):
            parse_romraider_xml(xxe)

        neg_addr = """<roms><rom><romid><xmlid>N</xmlid><internalidaddress>0</internalidaddress><internalidstring>N</internalidstring></romid>
          <table name="Bad" type="1D" storageaddress="-0x10" storagetype="uint8"/></rom></roms>"""
        with self.assertRaises(ValueError):
            parse_romraider_xml(neg_addr)

    def test_xml_axis_name_merge_size_sync_scalingbase_precedence_and_edge_cases(self):
        xml_text = """<?xml version="1.0" encoding="UTF-8"?>
<roms>
  <scalingbase name="SharedScale" units="raw" expression="x" to_byte="x" format="0"/>

  <rom>
    <romid><xmlid>B1</xmlid><endian>big</endian><filesize>256</filesize></romid>
    <table name="Map3D" type="3D" category="Fuel" storagetype="uint8" sizex="4" sizey="2">
      <scaling name="SharedScale"/>
      <table name="Load" type="X Axis" storagetype="uint8" sizex="4">
        <scaling units="g/rev" expression="x*0.1" to_byte="x/0.1" format="0.0"/>
      </table>
      <table name="RPM" type="Y Axis" storagetype="uint8" sizey="2">
        <scaling units="RPM" expression="x*50" to_byte="x/50" format="0"/>
      </table>
    </table>
    <table name="Map2D" type="2D" category="Fuel" storagetype="uint8" sizey="3">
      <scaling units="ms" expression="1000/x" to_byte="1000/x" format="0.0"/>
      <table name="Temp" type="Y Axis" storagetype="uint8" sizey="3">
        <scaling units="degC" expression="x-40" to_byte="x+40" format="0"/>
      </table>
    </table>
    <table name="AxisNoType" type="2D" category="Fuel" storagetype="uint8" sizex="2">
      <table name="Idx" type="X Axis" sizex="2"/>
    </table>
    <table name="Scalar1D" type="1D" category="Fuel" storagetype="hex" sizey="4">
      <scaling units="hex" expression="x" to_byte="x" format="hex"/>
    </table>
  </rom>

  <rom base="B1">
    <romid><xmlid>B2</xmlid></romid>
    <scalingbase name="SharedScale" units="scaled" expression="x*2" to_byte="x/2" format="0"/>
  </rom>

  <rom base="B2">
    <romid><xmlid>C1</xmlid><internalidaddress>0000</internalidaddress><internalidstring>C1</internalidstring></romid>
    <!-- Child axes omit type and appear in swapped order (RPM then Load), plus Load shrinks sizex 4->3 -->
    <table name="Map3D" storageaddress="0x0040">
      <table name="RPM" storageaddress="0x0020"/>
      <table name="Load" storageaddress="0x0030" sizex="3"/>
    </table>
    <!-- Unnamed 2D child axis without type must merge into parent Y Axis -->
    <table name="Map2D" storageaddress="0x0060">
      <table storageaddress="0x0050"/>
    </table>
    <table name="AxisNoType" storageaddress="0x0070">
      <table type="X Axis" storageaddress="0x0074"/>
    </table>
    <table name="Scalar1D" storageaddress="0x0080"/>
  </rom>
</roms>
"""
        pack = parse_romraider_xml(xml_text)
        rom_def = pack.by_id("C1")
        assert rom_def is not None

        # 1) B2's <rom><scalingbase> override survived through C1 (not clobbered by <roms><scalingbase>).
        m3 = rom_def.table_by_name("Map3D")
        assert m3 is not None and m3.scaling is not None
        self.assertEqual(m3.scaling.units, "scaled")
        self.assertAlmostEqual(m3.scaling.raw_to_eng(5), 10.0)
        # 2) Swapped child axes matched by name, and sizex=3 synced to table.size_x.
        assert m3.x_axis is not None and m3.y_axis is not None
        self.assertEqual(m3.x_axis.name, "Load")
        self.assertEqual(m3.x_axis.address, 0x30)
        self.assertEqual(m3.y_axis.name, "RPM")
        self.assertEqual(m3.y_axis.address, 0x20)
        self.assertEqual(m3.size_x, 3)
        self.assertEqual(m3.x_axis.length, 3)

        # 3) Unnamed 2D child axis inherited parent Y Axis metadata, and raw 0 in 1000/x yields NaN safely.
        m2 = rom_def.table_by_name("Map2D")
        assert m2 is not None and m2.x_axis is not None
        self.assertEqual(m2.x_axis.name, "Temp")
        self.assertEqual(m2.x_axis.address, 0x50)
        self.assertTrue(m2.x_axis.is_editable)

        # 4) ROM axis without storagetype defaults to uint8; 1D normalizes to 1x1; hex paste/math works.
        ax_nt = rom_def.table_by_name("AxisNoType")
        assert ax_nt is not None and ax_nt.x_axis is not None
        self.assertEqual(ax_nt.x_axis.storage_type, "uint8")
        self.assertTrue(ax_nt.x_axis.is_editable)

        sc = rom_def.table_by_name("Scalar1D")
        assert sc is not None
        self.assertEqual(sc.byte_length, 1)

        buf = bytearray(256)
        buf[0:2] = b"C1"
        buf[0x60:0x63] = bytes([0, 10, 20])  # raw 0 triggers 1000/0 -> NaN
        buf[0x80] = 0x5A
        session = RomSession(rom_def, bytes(buf))
        self.assertTrue(math.isnan(session.read_cell(m2.id, 0, 0)))
        self.assertAlmostEqual(session.read_cell(m2.id, 0, 1), 100.0)
        # compute_diff_summary must not crash on 1/0 cells.
        self.assertEqual(compute_diff_summary(session, against="stock"), [])

        # Hex TSV copy/paste and PCLink math round-trip.
        tsv = copy_selection_tsv(session, sc.id, [(0, 0)])
        self.assertEqual(tsv, "0x5A")
        self.assertEqual(paste_selection_tsv(session, sc.id, (0, 0), "0xA5"), 1)
        self.assertEqual(session.working[0x80], 0xA5)
        self.assertEqual(apply_pclink_math(session, sc.id, [(0, 0)], "=0x3C"), 1)
        self.assertEqual(session.working[0x80], 0x3C)

        # macOS __MACOSX/._*.xml entries in ZIP must be ignored.
        with tempfile.TemporaryDirectory() as tmp:
            zip_path = Path(tmp) / "macos_pack.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("__MACOSX/._def.xml", b"\x00\x05\x16\x07binary appledouble")
                zf.writestr("def.xml", xml_text)
            zip_pack = load_definition_pack(zip_path)
            self.assertEqual(zip_pack.rom_ids(), ("C1",))


class DefinitionManagerTest(unittest.TestCase):
    def test_priority_order_cross_file_inheritance_automatch_and_settings_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            # Split base and child across two XML files to verify cross-file <rom base="...">.
            base_xml = tmp_dir / "00_base.xml"
            base_xml.write_text(
                """<roms>
                  <rom>
                    <romid><xmlid>EXTBASE</xmlid><endian>big</endian><filesize>256</filesize></romid>
                    <table name="Shared Map" type="1D" category="Fuel" storagetype="uint8">
                      <scaling units="raw" expression="x" to_byte="x" format="0"/>
                    </table>
                  </rom>
                </roms>""",
                encoding="utf-8",
            )
            child_xml = tmp_dir / "10_child.xml"
            child_xml.write_text(
                """<roms>
                  <rom base="EXTBASE">
                    <romid>
                      <xmlid>CUSTOM_A</xmlid>
                      <internalidaddress>0010</internalidaddress>
                      <internalidstring>CSTM</internalidstring>
                    </romid>
                    <table name="Shared Map" storageaddress="0x0040"/>
                  </rom>
                </roms>""",
                encoding="utf-8",
            )
            override_xml = tmp_dir / "20_override.xml"
            override_xml.write_text(
                """<roms>
                  <rom base="EXTBASE">
                    <romid>
                      <xmlid>CUSTOM_OVERRIDE</xmlid>
                      <internalidaddress>0010</internalidaddress>
                      <internalidstring>CSTM</internalidstring>
                    </romid>
                    <table name="Shared Map" storageaddress="0x0040"/>
                  </rom>
                </roms>""",
                encoding="utf-8",
            )
            missing_xml = tmp_dir / "missing.xml"
            json_pack_path, synth_rom_path, _pack, _reg = _build_synthetic_fixture(tmp_dir)

            mgr = DefinitionManager(
                [
                    DefinitionSourceEntry(str(override_xml), enabled=True),
                    DefinitionSourceEntry(str(child_xml), enabled=True),
                    DefinitionSourceEntry(str(base_xml), enabled=True),
                    DefinitionSourceEntry(str(missing_xml), enabled=True),
                    DefinitionSourceEntry(str(json_pack_path), enabled=True),
                ]
            )
            pack, statuses = mgr.load_all()
            self.assertEqual(len(statuses), 5)
            # Missing entry reports error without blocking valid XML and JSON sources.
            self.assertFalse(statuses[3].loaded)
            self.assertIn("not found", statuses[3].error)
            self.assertTrue(statuses[0].loaded)
            self.assertTrue(statuses[1].loaded)
            self.assertTrue(statuses[4].loaded)

            # Synthetic CSTM image matches highest-priority CUSTOM_OVERRIDE first.
            cstm_bin = bytearray(256)
            cstm_bin[0x10:0x14] = b"CSTM"
            matched = mgr.match_image(cstm_bin)
            self.assertIsNotNone(matched)
            assert matched is not None
            self.assertEqual(matched.rom_id.xmlid, "CUSTOM_OVERRIDE")

            # Synthetic SYNTH01 stock image auto-matches against the JSON pack in the same manager.
            synth_bytes = synth_rom_path.read_bytes()
            matched_synth = mgr.match_image(synth_bytes)
            self.assertIsNotNone(matched_synth)
            assert matched_synth is not None
            self.assertEqual(matched_synth.rom_id.xmlid, "SYNTH01")

            # Moving override down swaps priority so CUSTOM_A wins.
            self.assertTrue(mgr.move(0, 1))
            mgr.load_all()
            matched2 = mgr.match_image(cstm_bin)
            assert matched2 is not None
            self.assertEqual(matched2.rom_id.xmlid, "CUSTOM_A")

            # Disabling CUSTOM_A falls back to CUSTOM_OVERRIDE.
            self.assertTrue(mgr.set_enabled(0, False))
            mgr.load_all()
            matched3 = mgr.match_image(cstm_bin)
            assert matched3 is not None
            self.assertEqual(matched3.rom_id.xmlid, "CUSTOM_OVERRIDE")

            # Persist ordered definition_sources through settings.save() / settings.load().
            settings_path = tmp_dir / "settings.json"
            s_out = dashboard_settings.Settings(
                definition_sources=tuple(
                    dashboard_settings.DefinitionSourceSetting(
                        path=e.path, enabled=e.enabled
                    )
                    for e in mgr.entries()
                )
            )
            dashboard_settings.save(settings_path, s_out)
            s_in = dashboard_settings.load(settings_path)
            self.assertEqual(len(s_in.definition_sources), 5)
            self.assertEqual(s_in.definition_sources[0].path, str(child_xml))
            self.assertFalse(s_in.definition_sources[0].enabled)
            self.assertEqual(s_in.definition_sources[1].path, str(override_xml))
            self.assertTrue(s_in.definition_sources[1].enabled)

    def test_security_xxe_utf16_zip_bomb_recursion_and_encoding(self) -> None:
        from nulz.rom import defs as rom_defs
        from nulz.rom.romraider_xml import MAX_INHERITANCE_DEPTH

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            prov = RomRaiderXmlProvider()

            # UTF-16 / UTF-16LE / UTF-16BE XXE/ENTITY declarations must all be rejected.
            xxe = (
                '<?xml version="1.0" encoding="UTF-16"?>'
                '<!DOCTYPE foo [<!ENTITY xxe "pwned">]>'
                "<roms><rom><romid><xmlid>&xxe;</xmlid>"
                "<internalidaddress>0</internalidaddress>"
                "<internalidstring>pwned</internalidstring></romid></rom></roms>"
            )
            for enc in ("utf-16", "utf-16-le", "utf-16-be"):
                xp = tmp_dir / f"xxe_{enc}.xml"
                xp.write_bytes(xxe.encode(enc))
                with self.assertRaisesRegex(ValueError, "DOCTYPE/ENTITY"):
                    prov.load(xp)

            # Comment mentioning <!DOCTYPE must NOT false-positive.
            comment_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                "<roms><!-- Note: <!DOCTYPE not used -->"
                "<rom><romid><xmlid>CMT1</xmlid>"
                "<internalidaddress>0</internalidaddress>"
                "<internalidstring>CMT1</internalidstring></romid>"
                '<table name="S" type="1D" storageaddress="0x10" storagetype="uint8"/>'
                "</rom></roms>"
            )
            self.assertEqual(parse_romraider_xml(comment_xml).rom_ids(), ("CMT1",))

            # ISO-8859-1 degree symbol is preserved verbatim (no UTF-8 replacement char).
            latin1 = (
                '<?xml version="1.0" encoding="ISO-8859-1"?>'
                "<roms><rom><romid><xmlid>DEG1</xmlid>"
                "<internalidaddress>0</internalidaddress>"
                "<internalidstring>DEG1</internalidstring></romid>"
                '<table name="Temp" type="1D" storageaddress="0x10" storagetype="uint8">'
                '<scaling units="\xb0C" expression="x-40" to_byte="x+40" format="0.0"/>'
                "</table></rom></roms>"
            ).encode("latin-1")
            lp = tmp_dir / "latin1.xml"
            lp.write_bytes(latin1)
            lpack = prov.load(lp)
            self.assertEqual(lpack.roms[0].tables[0].scaling.units, "\xb0C")  # type: ignore[union-attr]

            # ZIP bomb guard rejects entries exceeding MAX_DEF_FILE_BYTES.
            zp = tmp_dir / "bomb.zip"
            with zipfile.ZipFile(zp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("huge.xml", b"<roms>" + b" " * (rom_defs.MAX_DEF_FILE_BYTES + 128) + b"</roms>")
            with self.assertRaisesRegex(ValueError, "exceeds.*limit"):
                prov.load(zp)

            # Deep reverse-ordered inheritance chain raises controlled ValueError (not RecursionError).
            n_chain = MAX_INHERITANCE_DEPTH + 10
            parts = ["<roms>"]
            for i in range(n_chain, 0, -1):
                parts.append(f'<rom base="R{i - 1}"><romid><xmlid>R{i}</xmlid></romid></rom>')
            parts.append(
                "<rom><romid><xmlid>R0</xmlid><internalidaddress>0</internalidaddress>"
                "<internalidstring>R0</internalidstring></romid></rom></roms>"
            )
            with self.assertRaisesRegex(ValueError, "depth exceeds limit"):
                parse_romraider_xml("".join(parts))

            # JEP constant overflow and non-finite literals raise ValueError.
            with self.assertRaises(ValueError):
                eval_scaling_expr("9" * 400, 1.0)
            with self.assertRaises(ValueError):
                eval_scaling_expr("1e400", 1.0)

    def test_romraider_xml_real_world_features_and_inheritance_hardening(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            # Cross-file scalingbase-only file + child scalingbase precedence + <scaling base="...">
            sc_only = tmp_dir / "scalings.xml"
            sc_only.write_text(
                '<roms><scalingbase name="DegC" units="degC" expression="x-40" to_byte="x+40" format="0.0"/>'
                '<scalingbase name="SharedS" units="OLD" expression="x" to_byte="x" format="0"/></roms>',
                encoding="utf-8",
            )
            base_xml = tmp_dir / "base.xml"
            base_xml.write_text(
                """<roms>
                  <scalingbase name="SharedS" units="PARENT_FILE" expression="x*2" to_byte="x/2" format="0.0"/>
                  <rom>
                    <romid><xmlid>B1</xmlid><filesize>512k</filesize></romid>
                    <table name="Temp" type="1D" storagetype="uint8" category="Fuel///Temp" userlevel="high">
                      <scaling base="DegC"/>
                      <scaling units="degF" expression="x*1.8-40" to_byte="(x+40)/1.8" format="0.0"/>
                    </table>
                    <table name="OverS" type="1D" storagetype="uint8">
                      <scaling base="SharedS"/>
                    </table>
                    <table name="RoScale" type="1D" storagetype="uint8">
                      <scaling units="deg" expression="x*0.5" format="0.0"/>
                    </table>
                    <table name="Sw" type="Switch" storagetype="uint16">
                      <state name="On" data="123"/>
                      <state name="Off" data="0000"/>
                    </table>
                    <table name="Map2D" type="2D" storagetype="uint8" sizex="3" flipx="true" flipy="true">
                      <table type="Static X Axis" sizex="3"><data>10</data><data>20</data><data>30</data></table>
                    </table>
                  </rom>
                </roms>""",
                encoding="utf-8",
            )
            child_dir = tmp_dir / "subdir"
            child_dir.mkdir()
            (child_dir / "fake.xml").mkdir()  # subdir named *.xml must not crash!
            (child_dir / "broken.xml").write_text("<roms><unclosed>", encoding="utf-8")
            child_xml = child_dir / "child.xml"
            child_xml.write_text(
                """<roms>
                  <scalingbase name="SharedS" units="CHILD_FILE" expression="x*3" to_byte="x/3" format="0.0"/>
                  <rom base="B1">
                    <romid>
                      <xmlid>C1</xmlid>
                      <internalidaddress>10000</internalidaddress>
                      <internalidhex>DE AD BE EF</internalidhex>
                      <offset>10000</offset>
                      <filesize>64</filesize>
                    </romid>
                    <table name="Temp" storageaddress="0x10010">
                      <scaling units="degC" format="0.00"/>
                    </table>
                    <table name="OverS" storageaddress="0x10011"/>
                    <table name="RoScale" storageaddress="0x10012"/>
                    <table name="Sw" storageaddress="0x10014">
                      <state name="On" data="01 23"/>
                    </table>
                    <table name="Map2D" storageaddress="0x10020"/>
                  </rom>
                  <rom base="C1">
                    <romid>
                      <xmlid>C1</xmlid>
                      <internalidaddress>10000</internalidaddress>
                      <internalidhex>DE AD BE EF</internalidhex>
                      <offset>10000</offset>
                      <filesize>64</filesize>
                    </romid>
                  </rom>
                </roms>""",
                encoding="utf-8",
            )

            mgr = DefinitionManager([DefinitionSourceEntry(str(tmp_dir), enabled=True)])
            pack, statuses = mgr.load_all()
            self.assertTrue(statuses[0].loaded)
            c1 = pack.by_id("C1")
            self.assertIsNotNone(c1)
            assert c1 is not None

            # Offset 0x10000 applied to internalidaddress and table addresses, matching internalidhex.
            img = bytearray(64)
            img[0:4] = bytes.fromhex("DEADBEEF")
            img[0x10] = 100
            img[0x12] = 20
            img[0x14:0x16] = b"\x01\x23"
            img[0x20:0x23] = bytes([1, 2, 3])
            self.assertTrue(c1.match_image(img))
            self.assertEqual(c1.rom_id.offset, 0x10000)

            temp = c1.table_by_name("Temp")
            assert temp is not None
            self.assertEqual(temp.address, 0x10)
            self.assertEqual(temp.category, "Fuel / Temp")
            self.assertEqual(temp.userlevel, 1)
            # Partial scaling override preserved expression/to_byte AND sibling degF scaling!
            self.assertEqual(temp.scaling.units, "degC")  # type: ignore[union-attr]
            self.assertEqual(temp.scaling.expression, "x-40")  # type: ignore[union-attr]
            self.assertEqual(temp.scaling.format, "0.00")  # type: ignore[union-attr]
            self.assertEqual(len(temp.available_scalings), 2)

            # Child file <roms><scalingbase> wins over parent file <roms><scalingbase>.
            overs = c1.table_by_name("OverS")
            assert overs is not None and overs.scaling is not None
            self.assertEqual(overs.scaling.units, "CHILD_FILE")

            # Missing to_byte on non-identity expression blocks silent corrupt write.
            ro = c1.table_by_name("RoScale")
            assert ro is not None
            sess = RomSession(c1, bytes(img))
            self.assertAlmostEqual(sess.read_cell(ro.id, 0, 0), 10.0)
            with self.assertRaisesRegex(ValueError, "read-only"):
                sess.write_table_cells(ro.id, {(0, 0): 10.0})

            # Partial <state> override preserved sibling Off state.
            sw = c1.table_by_name("Sw")
            assert sw is not None and sw.states is not None
            self.assertEqual([s.name for s in sw.states], ["On", "Off"])
            self.assertEqual(sess.read_switch_state(sw.id)[0], "On")

            # 2D flipx+flipy did NOT cancel via XOR, and Static X Axis was NOT reversed by tbl.flip_x.
            m2d = c1.table_by_name("Map2D")
            assert m2d is not None
            self.assertTrue(m2d.flip_x)
            self.assertEqual(sess.read_table_matrix(m2d.id), [[3.0, 2.0, 1.0]])
            self.assertEqual(sess.read_axis_values(m2d.id, "x"), [10.0, 20.0, 30.0])

            # Wildcard file_size == 0 must not steal exact file_size match; non-latin-1 ID must not crash.
            wild_pack = parse_romraider_xml(
                """<roms>
                  <rom><romid><xmlid>BAD_UTF</xmlid><internalidaddress>0</internalidaddress><internalidstring>Ω</internalidstring></romid></rom>
                  <rom><romid><xmlid>WILD</xmlid><internalidaddress>0</internalidaddress><internalidstring>ABCD</internalidstring></romid></rom>
                  <rom><romid><xmlid>EXACT</xmlid><internalidaddress>0</internalidaddress><internalidstring>ABCD</internalidstring><filesize>64</filesize></romid></rom>
                </roms>"""
            )
            sample = bytearray(64)
            sample[0:4] = b"ABCD"
            matched = wild_pack.match_image(sample)
            self.assertIsNotNone(matched)
            assert matched is not None
            self.assertEqual(matched.rom_id.xmlid, "EXACT")

            # Out-of-range BitwiseSwitch position rejected at parse time.
            with self.assertRaisesRegex(ValueError, "out of range"):
                parse_romraider_xml(
                    """<roms><rom><romid><xmlid>BWBAD</xmlid><internalidaddress>0</internalidaddress><internalidstring>B</internalidstring></romid>
                    <table name="BW" type="BitwiseSwitch" storageaddress="0x10" storagetype="uint8">
                      <bit name="TooHigh" position="8"/>
                    </table></rom></roms>"""
                )

    def test_signed_bitwise_bitmask_revert_undo_mirrors_and_nan_ops(self) -> None:
        from nulz.rom import ops
        from nulz.rom.defs import BitDef, RomDefinition, RomIdDef, SwitchStateDef, TableDef
        from nulz.rom.tracker import interpolate_map_output

        # Signed int8 BitwiseSwitch MSB + shared bit_mask (0x7F / 0x80) with mirror + 4B bloblist Switch + NaN float 2D.
        t_bw = TableDef(
            id="bw_i8", type="BitwiseSwitch", name="BW i8", category="G", description="",
            address=0x10, storage_type="int8", endian="big", size_x=1, size_y=1,
            bits=(BitDef("LSB", 0), BitDef("MSB", 7)),
        )
        t_lo = TableDef(
            id="m_lo", type="1D", name="Mask Lo", category="G", description="",
            address=0x20, storage_type="int8", endian="big", size_x=1, size_y=1,
            bit_mask=0x7F, scaling=ScalingDef(), mirrors=(0x30,),
        )
        t_hi = TableDef(
            id="m_hi", type="1D", name="Mask Hi", category="G", description="",
            address=0x20, storage_type="int8", endian="big", size_x=1, size_y=1,
            bit_mask=0x80, scaling=ScalingDef(), mirrors=(0x30,),
        )
        t_sw = TableDef(
            id="sw_blob", type="Switch", name="BlobSw", category="G", description="",
            address=0x40, storage_type="bloblist", endian="big", size_x=4, size_y=1,
            states=(SwitchStateDef("A", b"\x01\x02\x03\x04"), SwitchStateDef("B", b"\xAA\xBB\xCC\xDD")),
        )
        t_fl = TableDef(
            id="fl_2d", type="2D", name="Float2D", category="G", description="",
            address=0x50, storage_type="float", endian="big", size_x=4, size_y=1,
            scaling=ScalingDef(units="raw", expression="x*2", to_raw="x/2", format="0.00"),
        )
        rdef = RomDefinition(
            rom_id=RomIdDef(xmlid="HARD", internal_id_address=0, internal_id_string="HARD", file_size=128),
            checksum_layout=None,
            tables=(t_bw, t_lo, t_hi, t_sw, t_fl),
        )
        buf = bytearray(128)
        buf[0:4] = b"HARD"
        buf[0x10] = 0x00
        buf[0x20] = 0x85  # lo=5, hi=0x80
        buf[0x30] = 0x01  # diverged mirror (lo=1, hi=0)
        buf[0x40:0x44] = b"\x01\x02\x03\x04"
        struct.pack_into(">4f", buf, 0x50, 1.0, float("nan"), 3.0, 5.0)

        sess = RomSession(rdef, bytes(buf))

        # Signed int8 BitwiseSwitch MSB toggle ON and OFF preserves bits 0..6.
        self.assertTrue(sess.write_bitwise_bit("bw_i8", "MSB", True))
        self.assertEqual(sess.working[0x10], 0x80)
        self.assertEqual(sess.read_bitwise_state("bw_i8"), {"LSB": False, "MSB": True})
        self.assertTrue(sess.write_bitwise_bit("bw_i8", "MSB", False))
        self.assertEqual(sess.working[0x10], 0x00)

        # resync_mirrors synchronizes BOTH shared bit_mask tables on the same mirror address.
        synced = sess.resync_mirrors()
        self.assertEqual(synced, 2)
        self.assertEqual(sess.working[0x30], 0x85)
        # compute_diff_summary sees mirror-only change.
        diff_ids = {d.table_id for d in ops.compute_diff_summary(sess)}
        self.assertIn("m_lo", diff_ids)
        self.assertIn("m_hi", diff_ids)

        # undo_short_term on m_lo preserves concurrent edits to m_hi.
        sess.capture_short_term_baseline("m_lo")
        self.assertTrue(sess.write_table_cells("m_lo", {(0, 0): 12.0}))
        self.assertTrue(sess.write_table_cells("m_hi", {(0, 0): 0.0}))
        self.assertEqual(sess.working[0x20], 12)
        self.assertTrue(sess.undo_short_term("m_lo"))
        self.assertEqual(sess.working[0x20], 5)  # m_lo restored to 5, m_hi stayed 0!

        # revert_selection on 4-byte bloblist Switch reverts all 4 bytes cleanly.
        self.assertTrue(sess.write_switch_state("sw_blob", "B"))
        self.assertTrue(sess.revert_selection("sw_blob", {(0, 0)}))
        self.assertEqual(sess.read_switch_state("sw_blob"), ("A", b"\x01\x02\x03\x04"))

        # Numeric write on Switch is rejected.
        with self.assertRaises(ValueError):
            sess.write_table_cells("sw_blob", {(0, 0): 1.0})

        # Smooth, nudge, copy->paste TSV, and pct_diff survive NaN cells cleanly.
        self.assertTrue(ops.smooth_selection(sess, "fl_2d", [(0, 0), (0, 1), (0, 2)]))
        self.assertTrue(math.isnan(sess.read_cell("fl_2d", 0, 1)))
        tsv = ops.copy_selection_tsv(sess, "fl_2d", [(0, 0), (0, 1), (0, 2)])
        self.assertIn("--", tsv)
        ops.paste_selection_tsv(sess, "fl_2d", (0, 0), tsv)
        pct = ops.compute_view_matrix(sess, "fl_2d", "pct_diff")
        self.assertIsNone(pct[0][1])

        # ScalingDef printf/hex/-0.0/inf-step formatting + parse_pclink_expr edge cases.
        self.assertEqual(ScalingDef(format="%.0f").format_value(12.0), "12")
        self.assertEqual(ScalingDef(format="%.1f").format_value(12.34), "12.3")
        self.assertEqual(ScalingDef(format="%.3f").format_value(1.2345), "1.234")
        self.assertEqual(ScalingDef(format="0x00").format_value(255), "0xFF")
        self.assertEqual(ScalingDef(format="%02X").format_value(15), "0x0F")
        self.assertEqual(ScalingDef(format="hex").format_value(-1.0), "-0x01")
        self.assertEqual(ScalingDef(format="0.00").format_value(-0.0), "0.00")
        self.assertEqual(ScalingDef(fine=float("inf")).fine_step(), 1.0)
        self.assertAlmostEqual(ops.parse_pclink_expr("1.5e-2").value, 0.015)
        for bad_expr in ("--5%", "%-5%", "0x" + "F" * 300, "9" * 400):
            with self.assertRaises(ValueError):
                ops.parse_pclink_expr(bad_expr)

        # set_table_scaling("raw") returns identity even when primary units="raw" has x*2,
        # and rejects invalid ScalingDef or invalid axis name.
        raw_sc = sess.set_table_scaling("fl_2d", "raw")
        self.assertEqual(raw_sc.expression, "x")
        with self.assertRaises(ValueError):
            sess.set_table_scaling("fl_2d", ScalingDef(expression="1 +"))
        with self.assertRaises(ValueError):
            sess.active_axis_scaling("fl_2d", "z")  # type: ignore[arg-type]

        # interpolate_map_output returns None (not NaN) on NaN cells.
        self.assertIsNone(interpolate_map_output([[1.0, float("nan")], [2.0, 3.0]], 0.5, 0.5))

    def test_round2_xml_inheritance_scaling_jep_engine_and_checksums(self) -> None:
        from nulz.rom import checksums as rom_cs
        from nulz.rom import defs as rom_defs
        from nulz.rom import engine as rom_engine
        from nulz.rom import ops

        # 1. JEP log=log10, ln=natural log, fmod remainder, if(cond, a, b), &&/||/!
        self.assertAlmostEqual(rom_defs.eval_scaling_expr("log(x)", 100.0), 2.0)
        self.assertAlmostEqual(rom_defs.eval_scaling_expr("ln(e)", 0.0), 1.0)
        self.assertAlmostEqual(rom_defs.eval_scaling_expr("-7 % 4", 0.0), -3.0)
        self.assertEqual(rom_defs.eval_scaling_expr("if(x>127, x-256, x)", 200.0), -56.0)
        self.assertEqual(rom_defs.eval_scaling_expr("if(x>127 && x<250, 1, 0)", 200.0), 1.0)
        self.assertEqual(rom_defs.eval_scaling_expr("if(!x, 9, 2)", 0.0), 9.0)

        # 2. ScalingDef formatting: %f default 6 decimals, 0.0%, suffix dots, %04.4X, OOM clamp, coarse_step overflow.
        self.assertEqual(ScalingDef(format="%f").format_value(14.7), "14.700000")
        self.assertEqual(ScalingDef(format="0.0%").format_value(0.123), "12.3%")
        self.assertEqual(ScalingDef(format="0.00 deg.").format_value(12.345), "12.35")
        self.assertEqual(ScalingDef(format="0.00;-0.000").decimals(), 2)
        self.assertEqual(ScalingDef(format="%04.4X").format_value(0x2A), "0x002A")
        self.assertLessEqual(ScalingDef(format="%.999999999f").decimals(), 15)
        self.assertLessEqual(len(ScalingDef(format="%999999999X").format_value(1.0)), 40)
        self.assertTrue(math.isfinite(ScalingDef(fine=1e308).coarse_step()))

        # 3. RomRaider XML: scaling overrides, chained scalingbase, BitwiseSwitch sizey=4 & bit merge by position,
        # duplicate child tables, 2D X/Y axis mismatch, static axis size override, case-insensitive match,
        # orphan stub filtering, empty attrs, internalidhex with 0x tokens, and multi-ROM bad-base isolation.
        xml = """<roms>
          <scalingbase name="BaseA" units="deg" expression="x*0.5" to_byte="x*2" format="0.0"/>
          <scalingbase name="BaseB" base="BaseA" format="0.00"/>
          <scalingbase name="RPM50" units="RPM" expression="x*50" to_byte="x/50" format="0"/>
          <rom>
            <romid><xmlid>BASE</xmlid><offset>0x10</offset></romid>
            <table name="MAF" type="2D" category="Fuel" storagetype="uint16" endian="little" sizex="2">
              <scaling units="N/A" expression="x" to_byte="x" format="0"/>
              <table type="X Axis" name="V" storagetype="uint8" sizex="2"/>
            </table>
            <table name="RPMMap" type="1D" storagetype="uint8">
              <scaling units="RPM" expression="x*12.5" to_byte="x/12.5" format="0"/>
            </table>
            <table name="ROExpr" type="1D" storagetype="uint8">
              <scaling units="RPM" expression="x*50" to_byte="x/50" format="0"/>
            </table>
            <table name="Chained" type="1D" storagetype="uint8">
              <scaling base="BaseB"/>
            </table>
            <table name="CIDMask" type="BitwiseSwitch" sizey="4">
              <bit position="31" name="OldBit31"/>
            </table>
            <table name="TFP" type="2D" storagetype="uint8" sizex="2">
              <table type="Static X Axis" sizex="2"><data>10</data><data>20</data></table>
            </table>
            <table name="StaticShrink" type="2D" storagetype="uint8" sizex="4">
              <table type="Static X Axis" sizex="4"><data>1</data><data>2</data><data>3</data><data>4</data></table>
            </table>
            <table name="ParentOnly" type="1D" storagetype="uint8" storageaddress="0x30"/>
          </rom>
          <rom base="BASE">
            <romid>
              <xmlid>CHILD1</xmlid>
              <internalidaddress>0x10</internalidaddress>
              <internalidhex>0x31 0x4A</internalidhex>
              <offset>0x0</offset>
            </romid>
            <table name="maf" storageaddress="0x20" category="" endian="">
              <scaling units="Airflow g/s" expression="x*0.25" to_raw="x*4" format="0.00"/>
              <table type="Y Axis" storageaddress="0x28"/>
            </table>
            <table name="MAF" storageaddress="0x30"/>
            <table name="RPMMap" storageaddress="0x34">
              <scaling base="RPM50"/>
            </table>
            <table name="ROExpr" storageaddress="0x35">
              <scaling units="RPM" expression="x*12.5"/>
            </table>
            <table name="Chained" storageaddress="0x36"/>
            <table name="CIDMask" storageaddress="0x38">
              <bit position="31" name="NewBit31"/>
            </table>
            <table name="TFP" storageaddress="0x40">
              <table type="Y Axis" storageaddress="0x44"/>
            </table>
            <table name="StaticShrink" storageaddress="0x48" sizex="2">
              <table type="Static X Axis" sizex="2"/>
            </table>
            <table name="OrphanStub" storageaddress="0x50"/>
          </rom>
          <rom base="MISSING_BASE">
            <romid><xmlid>BROKEN_CHILD</xmlid><internalidaddress>0</internalidaddress><internalidstring>BRK</internalidstring></romid>
          </rom>
        </roms>"""
        pack = parse_romraider_xml(xml)
        self.assertEqual(pack.rom_ids(), ("CHILD1",))
        rom = pack.roms[0]
        img = bytearray(0x80)
        img[0x10:0x12] = b"\x31\x4A"
        self.assertTrue(rom.match_image(img))
        mafs = [t for t in rom.tables if t.name.lower() == "maf"]
        self.assertEqual(len(mafs), 2)
        self.assertEqual(mafs[0].category, "Fuel")
        self.assertEqual(mafs[0].endian, "little")
        self.assertEqual(mafs[0].scaling.units, "Airflow g/s")  # type: ignore[union-attr]
        self.assertAlmostEqual(mafs[0].scaling.eng_to_raw(2.0), 8.0)  # type: ignore[union-attr]
        self.assertEqual(mafs[0].x_axis.address, 0x28)  # type: ignore[union-attr]
        self.assertEqual(mafs[1].type, "2D")
        self.assertEqual(mafs[1].storage_type, "uint16")
        rpm_tbl = rom.table_by_name("RPMMap")
        assert rpm_tbl is not None and rpm_tbl.scaling is not None
        self.assertAlmostEqual(rpm_tbl.scaling.raw_to_eng(2.0), 100.0)
        ro_tbl = rom.table_by_name("ROExpr")
        assert ro_tbl is not None and ro_tbl.scaling is not None
        self.assertFalse(ro_tbl.scaling.is_writable)
        ch_tbl = rom.table_by_name("Chained")
        assert ch_tbl is not None and ch_tbl.scaling is not None
        self.assertEqual(ch_tbl.scaling.units, "deg")
        self.assertEqual(ch_tbl.scaling.format, "0.00")
        cid = rom.table_by_name("CIDMask")
        assert cid is not None and cid.bits is not None
        self.assertEqual(cid.storage_type, "uint32")
        self.assertEqual(len(cid.bits), 1)
        self.assertEqual(cid.bits[0].name, "NewBit31")
        tfp = rom.table_by_name("TFP")
        assert tfp is not None and tfp.x_axis is not None
        self.assertEqual(tfp.x_axis.kind, "rom")
        self.assertEqual(tfp.x_axis.address, 0x44)
        sshrink = rom.table_by_name("StaticShrink")
        assert sshrink is not None
        self.assertEqual(sshrink.size_x, 2)
        self.assertIsNone(rom.table_by_name("OrphanStub"))
        parent_only = rom.table_by_name("ParentOnly")
        assert parent_only is not None
        self.assertEqual(parent_only.address, 0x20)  # 0x30 - parent offset 0x10

        # 4. Cross-file same-xmlid overlay + local scalingbase precedence + parse error propagation in DefinitionManager.
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            base_f = td / "base.xml"
            base_f.write_text(
                '<roms><scalingbase name="S1" units="u" expression="x*2" to_byte="x/2"/>'
                '<rom><romid><xmlid>OV1</xmlid><internalidaddress>0</internalidaddress>'
                '<internalidstring>OV1</internalidstring></romid>'
                '<table name="T1" type="1D" storageaddress="0x10" storagetype="uint8"><scaling base="S1"/></table>'
                "</rom></roms>",
                encoding="utf-8",
            )
            ov_f = td / "overlay.xml"
            ov_f.write_text(
                '<roms><scalingbase name="S1" units="u" expression="x*99" to_byte="x/99"/>'
                '<rom base="OV1"><romid><xmlid>OV1</xmlid></romid>'
                '<table name="T1" storageaddress="0x12"/>'
                "</rom></roms>",
                encoding="utf-8",
            )
            low_dir = td / "low"
            low_dir.mkdir()
            (low_dir / "00_sb.xml").write_text(
                '<roms><scalingbase name="S1" units="u" expression="x*3" to_byte="x/3"/></roms>',
                encoding="utf-8",
            )
            (low_dir / "10_rom.xml").write_text(
                '<roms><rom><romid><xmlid>LOW1</xmlid><internalidaddress>0</internalidaddress>'
                '<internalidstring>LOW1</internalidstring></romid>'
                '<table name="T" type="1D" storageaddress="0x10" storagetype="uint8"><scaling base="S1"/></table>'
                "</rom></roms>",
                encoding="utf-8",
            )
            broken_dir = td / "broken_dir"
            broken_dir.mkdir()
            (broken_dir / "a_base.xml").write_text(
                "<roms><rom><romid><xmlid>AB</xmlid></romid></rom></roms>",
                encoding="utf-8",
            )
            (broken_dir / "b_bad.xml").write_text("<roms><rom><broken", encoding="utf-8")

            mgr = DefinitionManager(
                [
                    DefinitionSourceEntry(str(ov_f)),
                    DefinitionSourceEntry(str(base_f)),
                    DefinitionSourceEntry(str(low_dir)),
                    DefinitionSourceEntry(str(broken_dir)),
                ]
            )
            mpack, mstatuses = mgr.load_all()
            self.assertTrue(mstatuses[0].loaded)
            self.assertEqual(mpack.by_id("OV1").tables[0].address, 0x12)  # type: ignore[union-attr]
            self.assertAlmostEqual(
                mpack.by_id("LOW1").tables[0].scaling.raw_to_eng(1.0), 3.0  # type: ignore[union-attr]
            )
            self.assertFalse(mstatuses[3].loaded)

        # 5. BitwiseSwitch shared-byte preservation, overlapping bit_mask resync, _merge_byte_edits pop,
        # interpolate_axis negative index guard, apply_pclink_math NaN skip, compute_diff_summary short compare.
        bw_a = TableDef(
            id="bw_a", type="BitwiseSwitch", name="A", category="Cfg", description="",
            address=0x00, storage_type="uint8", endian="big", size_x=1, size_y=1,
            bits=(BitDef(name="b0", position=0),),
        )
        bw_b = TableDef(
            id="bw_b", type="BitwiseSwitch", name="B", category="Cfg", description="",
            address=0x00, storage_type="uint8", endian="big", size_x=1, size_y=1,
            bits=(BitDef(name="b7", position=7),),
        )
        m1 = TableDef(
            id="m1", type="1D", name="M1", category="Cfg", description="",
            address=0x04, storage_type="uint16", endian="big", size_x=1, size_y=1,
            bit_mask=0x0003, scaling=ScalingDef(), mirrors=(0x10,),
        )
        m2 = TableDef(
            id="m2", type="1D", name="M2", category="Cfg", description="",
            address=0x05, storage_type="uint8", endian="big", size_x=1, size_y=1,
            bit_mask=0xF0, scaling=ScalingDef(), mirrors=(0x11,),
        )
        m3 = TableDef(
            id="m3", type="1D", name="M3", category="Cfg", description="",
            address=0x04, storage_type="uint16", endian="big", size_x=1, size_y=1,
            bit_mask=0x000C, scaling=ScalingDef(), mirrors=(0x10,),
        )
        flt_tbl = TableDef(
            id="flt", type="2D", name="Flt", category="Test", description="",
            address=0x20, storage_type="float", endian="big", size_x=3, size_y=1,
            scaling=ScalingDef(),
            x_axis=AxisDef(
                kind="rom", name="X", address=0x30, storage_type="uint8",
                endian="big", length=4, scaling=ScalingDef(), static_values=None,
            ),
        )
        mirror_only_short = TableDef(
            id="mshort", type="2D", name="MShort", category="Test", description="",
            address=0x38, storage_type="uint8", endian="big", size_x=2, size_y=1,
            scaling=ScalingDef(), mirrors=(0x08,),
        )
        srom = RomDefinition(
            rom_id=RomIdDef(xmlid="S1", internal_id_address=0, internal_id_string="", file_size=0x40),
            checksum_layout=None,
            tables=(bw_a, bw_b, m1, m2, m3, flt_tbl, mirror_only_short),
        )
        sbuf = bytearray(0x40)
        sbuf[0x04:0x06] = b"\x00\xAD"
        struct.pack_into(">3f", sbuf, 0x20, 10.0, float("nan"), 20.0)
        sbuf[0x30:0x34] = bytes([10, 20, 30, 100])
        sess = RomSession(srom, bytes(sbuf))
        sess.write_bitwise_bit("bw_a", "b0", True)
        sess.write_bitwise_bit("bw_b", "b7", True)
        self.assertEqual(sess.working[0x00], 0x81)
        sess.revert_table("bw_a")
        self.assertEqual(sess.working[0x00], 0x80)
        self.assertFalse(sess.is_table_modified("bw_a"))
        self.assertTrue(sess.is_table_modified("bw_b"))

        sess.resync_mirrors()
        self.assertEqual(sess.working[0x10:0x12], b"\x00\xAD")
        self.assertEqual(sess.check_mirror_parity(), [])
        self.assertEqual(
            rom_engine._merge_byte_edits(bytearray(b"\x11\x11"), {0: b"\x22\x22", 1: b"\x11"})[0].after,
            b"\x22",
        )
        self.assertEqual(ops.apply_pclink_math(sess, "flt", [(0, 0)], "+5t"), 2)
        with self.assertRaises(IndexError):
            ops.interpolate_axis(sess, "flt", "x", [-1, 0, 1])

        sess.compare_bytes = bytes(0x20)
        sess.working[0x08] = 5
        diffs = ops.compute_diff_summary(sess, against="compare")
        mshort_diff = next(d for d in diffs if d.table_id == "mshort")
        self.assertEqual(mshort_diff.mean_delta, 5.0)

        # 6. Checksum domain bounds & alignment validation.
        bad_layout = rom_defs.ChecksumLayoutDef(
            key="bad",
            rom_size=16,
            recalculation_order=("s1",),
            sum16_domains=(rom_defs.Sum16DomainDef(key="s1", field=0, start=2, end=15),),
            runtime32_domains=(),
            build_stock_prefix=None,
        )
        with self.assertRaises(rom_cs.ChecksumError):
            rom_cs.verify_checksums(bytes(16), bad_layout)

    def test_round3_hardening_jep_xml_checksums_and_stateful_invariants(self) -> None:
        from hashlib import sha256
        import json
        import random
        import zipfile
        from nulz.rom import checksums as rom_cs
        from nulz.rom import defs as rom_defs
        from nulz.rom import ops
        from nulz.rom.def_manager import DefinitionManager, DefinitionSourceEntry
        from nulz.rom.romraider_xml import (
            RomRaiderXmlProvider,
            _InheritanceSafetyError,
            parse_romraider_xml,
        )

        # 1. JEP unary '!' precedence, leading '!', and Python ternary 'a if (cond) else b'.
        self.assertEqual(rom_defs.eval_scaling_expr("!(x != 0)", 0.0), 1.0)
        self.assertEqual(rom_defs.eval_scaling_expr("! (x == 0)", 1.0), 1.0)
        self.assertEqual(rom_defs.eval_scaling_expr("!!x", 2.0), 1.0)
        self.assertEqual(rom_defs.eval_scaling_expr("1 + !x", 0.0), 2.0)
        self.assertEqual(rom_defs.eval_scaling_expr("x == !0", 1.0), 1.0)
        self.assertEqual(rom_defs.eval_scaling_expr("!x * 10", 0.0), 10.0)
        self.assertEqual(rom_defs.eval_scaling_expr("!(x > 5) + 1", 10.0), 1.0)
        self.assertEqual(rom_defs.eval_scaling_expr("!x == 2", 1.0), 0.0)
        self.assertEqual(rom_defs.eval_scaling_expr("x - 256 if (x > 127) else x", 200.0), -56.0)

        # 2. ScalingDef formats 0x%04X, %.1f%%, 0.0% + copy/paste TSV round-trip.
        sc_hex = ScalingDef(format="0x%04X")
        self.assertTrue(sc_hex.is_hex_format())
        self.assertEqual(sc_hex.format_value(255), "0x00FF")
        sc_printf_pct = ScalingDef(format="%.1f%%")
        self.assertEqual(sc_printf_pct.format_value(12.34), "12.3%")
        self.assertAlmostEqual(sc_printf_pct.parse_display_value("12.3%"), 12.3)

        sc_duty = ScalingDef(units="Duty", expression="x/255", to_raw="x*255", format="0.0%")
        t_pct = TableDef(
            id="t_pct", type="2D", name="Duty", category="Boost", description="",
            address=0x10, storage_type="uint8", endian="big", size_x=2, size_y=1, scaling=sc_duty,
        )
        pbuf = bytearray(0x20)
        pbuf[0x10:0x12] = bytes([128, 192])
        psess = RomSession(
            RomDefinition(RomIdDef("P1", 0, "", file_size=0x20), None, (t_pct,)),
            bytes(pbuf),
        )
        tsv = ops.copy_selection_tsv(psess, "t_pct", [(0, 0), (0, 1)])
        self.assertEqual(tsv, "50.2%\t75.3%")
        ops.paste_selection_tsv(psess, "t_pct", (0, 0), tsv)
        self.assertEqual(bytes(psess.working[0x10:0x12]), bytes([128, 192]))

        # 3. Windows-style '\' ZIP lookup in load_json_definition_pack.
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            win_zip = td / "win.zip"
            pack_doc = {
                "schema_version": 1,
                "roms": [
                    {
                        "rom_id": {
                            "xmlid": "WZ1",
                            "internal_id_address": 0,
                            "internal_id_string": "WZ1",
                            "file_size": 16,
                        },
                        "tables": [],
                    }
                ],
            }
            with zipfile.ZipFile(win_zip, "w") as zf:
                zf.writestr("defs\\rom-defs.json", json.dumps(pack_doc))
            loaded_zip = rom_defs.load_json_definition_pack(win_zip)
            self.assertEqual([r.rom_id.xmlid for r in loaded_zip.roms], ["WZ1"])

            # 4. RomRaiderXmlProvider.load re-raises _InheritanceSafetyError in multi-ROM files.
            cyc_xml = td / "cyc.xml"
            cyc_xml.write_text(
                "<roms>"
                "<rom><romid><xmlid>GOOD</xmlid><internalidaddress>0</internalidaddress><internalidstring>G</internalidstring></romid></rom>"
                "<rom base='CB'><romid><xmlid>CA</xmlid><internalidaddress>0</internalidaddress><internalidstring>A</internalidstring></romid></rom>"
                "<rom base='CA'><romid><xmlid>CB</xmlid><internalidaddress>0</internalidaddress><internalidstring>B</internalidstring></romid></rom>"
                "</roms>",
                encoding="utf-8",
            )
            with self.assertRaises(_InheritanceSafetyError):
                RomRaiderXmlProvider().load(cyc_xml)

            # 5. Same-xmlid overlay sorted before base file in a directory succeeds.
            ov_dir = td / "ovdir"
            ov_dir.mkdir()
            (ov_dir / "01_overlay.xml").write_text(
                "<roms><rom base='OVX'><romid><xmlid>OVX</xmlid></romid>"
                "<table name='Extra' type='1D' storageaddress='0x20' storagetype='uint8'/>"
                "</rom></roms>",
                encoding="utf-8",
            )
            (ov_dir / "02_base.xml").write_text(
                "<roms><rom><romid><xmlid>OVX</xmlid><internalidaddress>0</internalidaddress><internalidstring>OVX</internalidstring></romid>"
                "<table name='Base' type='1D' storageaddress='0x10' storagetype='uint8'/>"
                "</rom></roms>",
                encoding="utf-8",
            )
            ov_pack = RomRaiderXmlProvider().load(ov_dir)
            ov_rom = ov_pack.by_id("OVX")
            self.assertIsNotNone(ov_rom)
            self.assertEqual({t.name for t in ov_rom.tables}, {"Base", "Extra"})  # type: ignore[union-attr]

            # DefinitionManager.from_settings_list ignores non-string path=None.
            mgr_none = DefinitionManager.from_settings_list([{"path": None}, {"path": str(ov_dir)}])
            self.assertEqual(len(mgr_none.entries()), 1)

        # 6. XML inheritance: 2D cross-slot/sizey, 3-level stub clear, placeholder replace, internalidaddress offset.
        inh_xml = """<roms>
          <scalingbase name="RawU8" units="raw" expression="x" to_byte="x" storagetype="uint8" format="0" fineincrement="1" coarseincrement="10"/>
          <rom>
            <romid><xmlid>BASE</xmlid><offset>0x10000</offset><internalidaddress>0x12000</internalidaddress></romid>
            <table name="Static2D" type="2D" storagetype="uint8" sizex="4">
              <table type="Static X Axis" sizex="4"><data>1</data><data>2</data><data>3</data><data>4</data></table>
            </table>
            <table name="Rom2D" type="2D" storagetype="uint8" sizex="16">
              <table type="X Axis" storagetype="uint8" sizex="16"/>
            </table>
            <table name="PlaceholderTbl" type="1D" storagetype="uint16">
              <scaling base="RawU8"/>
            </table>
          </rom>
          <rom base="BASE">
            <romid><xmlid>MID</xmlid><offset>0x0</offset><internalidstring>MID1</internalidstring></romid>
            <table name="Static2D" storageaddress="0x100"><table type="Static Y Axis" sizey="2"/></table>
            <table name="Rom2D" storageaddress="0x200" sizey="8"><table storageaddress="0x300"/></table>
            <table name="PlaceholderTbl" storageaddress="0x400">
              <scaling units="Lambda" expression="x/32768" to_byte="x*32768" format="0.000"/>
            </table>
            <table name="LaterDefined" storageaddress="0x500"/>
          </rom>
          <rom base="MID">
            <romid><xmlid>MID</xmlid></romid>
            <table name="LaterDefined" type="1D" storagetype="uint16" category="Fuel">
              <scaling units="RPM" expression="x*12.5" to_byte="x/12.5"/>
            </table>
          </rom>
        </roms>"""
        inh_pack = parse_romraider_xml(inh_xml)
        mid = inh_pack.by_id("MID")
        self.assertIsNotNone(mid)
        assert mid is not None
        self.assertEqual(mid.rom_id.internal_id_address, 0x2000)
        self.assertEqual(mid.table_by_name("Static2D").size_x, 2)  # type: ignore[union-attr]
        self.assertEqual(mid.table_by_name("Rom2D").size_x, 8)  # type: ignore[union-attr]
        ph_tbl = mid.table_by_name("PlaceholderTbl")
        assert ph_tbl is not None and ph_tbl.scaling is not None
        self.assertEqual(ph_tbl.scaling.format, "0.000")
        self.assertIsNone(ph_tbl.scaling.fine)
        self.assertIsNotNone(mid.table_by_name("LaterDefined"))

        # 7. Checksum validation: retained_sum16 outside prefix, unaligned exclusions, bad recalculation_order.
        cs_img = bytearray(0x20)
        cs_img[0x10:0x14] = b"\x12\x34\x56\x78"
        bad_retained = rom_defs.ChecksumLayoutDef(
            key="bad_ret", rom_size=0x20, recalculation_order=("s1", "s2"),
            sum16_domains=(
                rom_defs.Sum16DomainDef("s1", field=0x00, start=0x02, end=0x10),
                rom_defs.Sum16DomainDef("s2", field=0x10, start=0x12, end=0x20),
            ),
            runtime32_domains=(),
            build_stock_prefix=rom_defs.StockPrefixDef(
                end=0x10, sha256=sha256(bytes(cs_img[:0x10])).hexdigest(), retained_sum16="s2"
            ),
        )
        with self.assertRaises(rom_cs.ChecksumError):
            rom_cs.verify_checksums(cs_img, bad_retained)
        bad_excl = rom_defs.ChecksumLayoutDef(
            key="bad_ex", rom_size=0x20, recalculation_order=("rt",),
            sum16_domains=(),
            runtime32_domains=(
                rom_defs.Runtime32DomainDef(
                    "rt", xor_field=0x00, sum_field=0x04, start=0x00, end=0x10,
                    exclusions=frozenset({0x02}),
                ),
            ),
            build_stock_prefix=None,
        )
        with self.assertRaises(rom_cs.ChecksumError):
            rom_cs.verify_checksums(cs_img, bad_excl)

        # 8. resync_mirrors does not poison _short_term, and empty BitwiseSwitch never clobbers neighbor.
        t_mir = TableDef(
            id="tm", type="1D", name="Mir", category="G", description="",
            address=0x10, storage_type="uint8", endian="big", size_x=1, size_y=1,
            scaling=ScalingDef(), mirrors=(0x14,),
        )
        bw_empty = TableDef(
            id="bw_empty", type="BitwiseSwitch", name="Empty", category="G", description="",
            address=0x18, storage_type="uint8", endian="big", size_x=1, size_y=1, bits=(),
        )
        bw_real = TableDef(
            id="bw_real", type="BitwiseSwitch", name="Real", category="G", description="",
            address=0x18, storage_type="uint8", endian="big", size_x=1, size_y=1,
            bits=(BitDef("b0", 0),),
        )
        mbuf = bytearray(0x20)
        mbuf[0x10] = 10
        mbuf[0x14] = 99
        msess = RomSession(
            RomDefinition(RomIdDef("M1", 0, "", file_size=0x20), None, (t_mir, bw_empty, bw_real)),
            bytes(mbuf),
        )
        msess.resync_mirrors("tm")
        msess.write_table_cells("tm", {(0, 0): 20.0})
        msess.undo_short_term("tm")
        self.assertEqual(msess.check_mirror_parity(), [])
        self.assertEqual(msess.working[0x10], 10)
        self.assertEqual(msess.working[0x14], 10)

        msess.write_bitwise_bit("bw_real", "b0", True)
        self.assertFalse(msess.is_table_modified("bw_empty"))
        msess.revert_table("bw_empty")
        self.assertEqual(msess.read_bitwise_state("bw_real"), {"b0": True})

        # 9. Deterministic 200-step stateful RomSession invariant fuzzer.
        rng = random.Random(1337)
        fz_buf = bytearray(0x20)
        fz_buf[0x10] = 10
        fz_buf[0x14] = 10
        fz_buf[0x18] = 0b0101_0000
        fzsess = RomSession(
            RomDefinition(RomIdDef("FZ", 0, "", file_size=0x20), None, (t_mir, bw_empty, bw_real)),
            bytes(fz_buf),
        )
        for _ in range(200):
            act = rng.choice(["w_tm", "w_bw", "undo", "redo", "st", "rev_tm", "rev_empty", "resync"])
            if act == "w_tm":
                fzsess.write_table_cells("tm", {(0, 0): float(rng.randrange(256))})
            elif act == "w_bw":
                fzsess.write_bitwise_bit("bw_real", "b0", rng.choice([True, False]))
            elif act == "undo":
                fzsess.undo()
            elif act == "redo":
                fzsess.redo()
            elif act == "st":
                fzsess.undo_short_term(rng.choice(["tm", "bw_real"]))
            elif act == "rev_tm":
                fzsess.revert_table("tm")
            elif act == "rev_empty":
                fzsess.revert_table("bw_empty")
            elif act == "resync":
                fzsess.resync_mirrors()
            self.assertEqual(fzsess.check_mirror_parity(), [])
            self.assertEqual(fzsess.working[0x18] & 0xFE, 0b0101_0000)
            self.assertEqual(
                fzsess.modified_byte_count(),
                sum(1 for a, b in zip(fzsess.stock_bytes, fzsess.working) if a != b),
            )


class TestStep0A2MultiRomAndChecksums(unittest.TestCase):
    """Reference-vector checksum providers, RomSessionManager, cross-ROM compare/copy, and Save/Save As."""

    def test_pluggable_checksum_providers_reference_vectors(self) -> None:
        import struct
        from nulz.rom.checksums import (
            SUBARU_16BIT_MAGIC,
            SUBARU_32BIT_MAGIC,
            default_checksum_registry,
            recalculate_rom_definition_checksums,
            resolve_checksum_provider,
            verify_rom_definition_checksums,
        )
        from nulz.rom.defs import XmlChecksumDef

        # Default core ChecksumRegistry is empty (populated dynamically by plugins).
        self.assertEqual(default_checksum_registry().providers(), ())
        reg = _subaru_checksum_registry()
        pids = [p.provider_id for p in reg.providers()]
        self.assertIn("subaru-32bit-denso", pids)
        self.assertIn("subaru-16bit", pids)

        # 1. Subaru 32-bit Denso (explicit region AND 12-byte descriptor table).
        sub32_def = RomDefinition(
            rom_id=RomIdDef("SUB32", 0, "SUB32", file_size=0x40),
            checksum_layout=None,
            tables=(),
            xml_checksums=(
                XmlChecksumDef(type="subarudbw", start=0x00, end=0x1F, sum_loc=0x1C),
            ),
        )
        p_s32 = resolve_checksum_provider(sub32_def, registry=reg)
        self.assertIsNotNone(p_s32)
        assert p_s32 is not None
        self.assertEqual(p_s32.provider_id, "subaru-32bit-denso")
        s32_buf = bytearray(0x40)
        for off in range(0, 0x1C, 4):
            struct.pack_into(">I", s32_buf, off, 0x01020304 + off)
        s32_fixed = recalculate_rom_definition_checksums(bytes(s32_buf), sub32_def, registry=reg)
        s32_rep = verify_rom_definition_checksums(s32_fixed, sub32_def, registry=reg)
        self.assertIsNotNone(s32_rep)
        assert s32_rep is not None
        self.assertTrue(s32_rep.valid)
        # Verify exact 32-bit modular sum equals SUBARU_32BIT_MAGIC.
        total32 = sum(struct.unpack_from(">8I", s32_fixed, 0)) & 0xFFFFFFFF
        self.assertEqual(total32, SUBARU_32BIT_MAGIC)
        s32_bad = bytearray(s32_fixed)
        s32_bad[0x04] ^= 0x80
        s32_bad_rep = verify_rom_definition_checksums(bytes(s32_bad), sub32_def, registry=reg)
        self.assertIsNotNone(s32_bad_rep)
        assert s32_bad_rep is not None
        self.assertFalse(s32_bad_rep.valid)

        # Subaru 32-bit descriptor table with two (start, end, checksum) entries.
        sub32_tbl_def = RomDefinition(
            rom_id=RomIdDef("SUB32T", 0, "SUB32T", file_size=0x80),
            checksum_layout=None,
            tables=(),
            xml_checksums=(XmlChecksumDef(type="subaru-32bit-denso", extra=(("table_addr", "0x40"),)),),
        )
        tbuf = bytearray(0x80)
        struct.pack_into(">I", tbuf, 0x00, 0x11223344)
        struct.pack_into(">I", tbuf, 0x20, 0x55667788)
        # Entry 0: [0x00, 0x1F] -> checksum @ 0x48; Entry 1: [0x20, 0x3F] -> checksum @ 0x54; terminator 0xFFFFFFFF
        struct.pack_into(">III", tbuf, 0x40, 0x00, 0x1F, 0)
        struct.pack_into(">III", tbuf, 0x4C, 0x20, 0x3F, 0)
        struct.pack_into(">III", tbuf, 0x58, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF)
        tfixed = recalculate_rom_definition_checksums(bytes(tbuf), sub32_tbl_def, registry=reg)
        trep = verify_rom_definition_checksums(tfixed, sub32_tbl_def, registry=reg)
        self.assertIsNotNone(trep)
        assert trep is not None
        self.assertTrue(trep.valid)
        self.assertEqual(len(trep.domains), 2)
        tbad = bytearray(tfixed)
        tbad[0x24] ^= 0x04
        tbad_rep = verify_rom_definition_checksums(bytes(tbad), sub32_tbl_def, registry=reg)
        self.assertIsNotNone(tbad_rep)
        assert tbad_rep is not None
        self.assertFalse(tbad_rep.valid)

        # 2. Subaru 16-bit (sum of uint16 BE == 0x5AA5).
        sub16_def = RomDefinition(
            rom_id=RomIdDef("SUB16", 0, "SUB16", file_size=0x20),
            checksum_layout=None,
            tables=(),
            xml_checksums=(
                XmlChecksumDef(type="subaru-16bit", start=0x00, end=0x1F, sum_loc=0x1E),
            ),
        )
        s16_buf = bytearray(range(0x20))
        s16_fixed = recalculate_rom_definition_checksums(bytes(s16_buf), sub16_def, registry=reg)
        s16_rep = verify_rom_definition_checksums(s16_fixed, sub16_def, registry=reg)
        self.assertIsNotNone(s16_rep)
        assert s16_rep is not None
        self.assertTrue(s16_rep.valid)
        total16 = sum(struct.unpack_from(">16H", s16_fixed, 0)) & 0xFFFF
        self.assertEqual(total16, SUBARU_16BIT_MAGIC)
        s16_bad = bytearray(s16_fixed)
        s16_bad[0x02] ^= 0x10
        s16_bad_rep = verify_rom_definition_checksums(bytes(s16_bad), sub16_def, registry=reg)
        self.assertIsNotNone(s16_bad_rep)
        assert s16_bad_rep is not None
        self.assertFalse(s16_bad_rep.valid)

        # 3. Unregistered ROM: clear non-blocking manual-override warning + successful export.
        no_cs_def = RomDefinition(
            rom_id=RomIdDef("NOCS", 0, "NOCS", file_size=0x20),
            checksum_layout=None,
            tables=(),
        )
        self.assertIsNone(resolve_checksum_provider(no_cs_def, registry=reg))
        no_cs_sess = RomSession(no_cs_def, b"NOCS" + b"\x00" * 0x1C, checksum_registry=reg)
        self.assertFalse(no_cs_sess.has_checksum_provider)
        self.assertIsNone(no_cs_sess.checksum_provider_info())
        self.assertTrue(any("manual-override" in w.lower() for w in no_cs_sess.warnings))
        self.assertIsNone(no_cs_sess.verify_checksums())
        exported = no_cs_sess.export_bytes(recalculate_checksums=True)
        self.assertEqual(exported, bytes(no_cs_sess.working))

    def test_rom_session_manager_cross_rom_compare_copy_and_save(self) -> None:
        from nulz.rom.manager import RomSessionManager
        from nulz.rom.ops import compute_diff_summary, compute_view_matrix

        sc_a = ScalingDef(name="deg", units="deg", expression="x", to_raw="x", format="%.1f")
        sc_b = ScalingDef(name="deg_half", units="deg", expression="x*0.5", to_raw="x*2", format="%.1f")
        sc_rpm = ScalingDef(name="rpm", units="RPM", expression="x*50", to_raw="x/50", format="%.0f")
        sc_kpa = ScalingDef(name="kpa", units="kPa", expression="x", to_raw="x", format="%.1f")
        sc_psi = ScalingDef(name="psi", units="psi", expression="x*0.145038", to_raw="x/0.145038", format="%.2f")

        def_a = RomDefinition(
            rom_id=RomIdDef("ROMA", 0, "ROMA", file_size=0x80),
            checksum_layout=None,
            tables=(
                TableDef(
                    id="a_ign", type="3D", name="Main Ignition", category="Ignition",
                    description="", address=0x10, storage_type="uint8", endian="big",
                    size_x=2, size_y=2, scaling=sc_a, scalings=(sc_a,),
                ),
                TableDef(
                    id="a_idle", type="2D", name="Idle Target", category="Idle",
                    description="", address=0x20, storage_type="uint8", endian="big",
                    size_x=3, size_y=1, scaling=sc_rpm, scalings=(sc_rpm,),
                    x_axis=AxisDef(
                        name="Coolant", kind="rom", length=3, address=0x28,
                        storage_type="uint8", endian="big", scaling=sc_a, static_values=(), scalings=(sc_a,),
                    ),
                ),
                TableDef(
                    id="a_boost", type="3D", name="Boost Target", category="Boost",
                    description="", address=0x30, storage_type="uint8", endian="big",
                    size_x=3, size_y=3, scaling=sc_kpa, scalings=(sc_kpa, sc_psi),
                ),
                TableDef(
                    id="a_sw", type="Switch", name="Cruise Switch", category="Switches",
                    description="", address=0x40, storage_type="uint8", endian="big",
                    size_x=1, size_y=1,
                    states=(SwitchStateDef("Off", b"\x00"), SwitchStateDef("On", b"\x01")),
                ),
                TableDef(
                    id="a_bw", type="BitwiseSwitch", name="DTC Mask", category="DTC",
                    description="", address=0x44, storage_type="uint8", endian="big",
                    size_x=1, size_y=1,
                    bits=(BitDef("P0001", 0), BitDef("P0002", 1)),
                ),
            ),
        )
        # ROM_B has DIFFERENT addresses, DIFFERENT table IDs, and DIFFERENT scaling (x*0.5)!
        def_b = RomDefinition(
            rom_id=RomIdDef("ROMB", 0, "ROMB", file_size=0x80),
            checksum_layout=None,
            tables=(
                TableDef(
                    id="b_ign_reloc", type="3D", name="Main Ignition", category="Ignition",
                    description="", address=0x50, storage_type="uint8", endian="big",
                    size_x=2, size_y=2, scaling=sc_b, scalings=(sc_b,),
                ),
                TableDef(
                    id="b_idle_reloc", type="2D", name="Idle Target", category="Idle",
                    description="", address=0x58, storage_type="uint8", endian="big",
                    size_x=3, size_y=1, scaling=sc_rpm, scalings=(sc_rpm,),
                    x_axis=AxisDef(
                        name="Coolant", kind="rom", length=3, address=0x60,
                        storage_type="uint8", endian="big", scaling=sc_a, static_values=(), scalings=(sc_a,),
                    ),
                ),
                TableDef(
                    id="b_boost_small", type="3D", name="Boost Target", category="Boost",
                    description="", address=0x68, storage_type="uint8", endian="big",
                    size_x=2, size_y=2, scaling=sc_kpa, scalings=(sc_kpa,),
                ),
                TableDef(
                    id="b_sw_reloc", type="Switch", name="Cruise Switch", category="Switches",
                    description="", address=0x70, storage_type="uint8", endian="big",
                    size_x=1, size_y=1,
                    states=(SwitchStateDef("Off", b"\x00"), SwitchStateDef("On", b"\x01")),
                ),
                TableDef(
                    id="b_bw_reloc", type="BitwiseSwitch", name="DTC Mask", category="DTC",
                    description="", address=0x74, storage_type="uint8", endian="big",
                    size_x=1, size_y=1,
                    bits=(BitDef("P0001", 0), BitDef("P0002", 1)),
                ),
            ),
        )
        pack = RomDefinitionPack(schema_version="1", roms=(def_a, def_b), source_path=None)

        buf_a = bytearray(0x80)
        buf_a[0:4] = b"ROMA"
        buf_a[0x10:0x14] = bytes([10, 12, 14, 16])  # Main Ignition: 10,12,14,16 deg
        buf_a[0x20:0x23] = bytes([14, 16, 18])      # Idle Target: 700, 800, 900 RPM
        buf_a[0x28:0x2B] = bytes([20, 50, 80])      # X axis
        buf_a[0x30:0x39] = bytes([100] * 9)         # Boost 3x3
        buf_a[0x40] = 0x00                          # Switch Off
        buf_a[0x44] = 0x01                          # P0001=True, P0002=False

        buf_b = bytearray(0x80)
        buf_b[0:4] = b"ROMB"
        buf_b[0x50:0x54] = bytes([24, 28, 32, 36])  # x*0.5 => 12,14,16,18 deg (+2 deg vs ROMA)
        buf_b[0x58:0x5B] = bytes([16, 18, 20])      # Idle Target: 800, 900, 1000 RPM
        buf_b[0x60:0x63] = bytes([25, 55, 85])      # X axis
        buf_b[0x68:0x6C] = bytes([120, 125, 130, 135])  # Boost 2x2
        buf_b[0x70] = 0x01                          # Switch On
        buf_b[0x74] = 0x02                          # P0001=False, P0002=True

        with tempfile.TemporaryDirectory() as td:
            p_a = Path(td) / "rom_a.bin"
            p_b = Path(td) / "rom_b.bin"
            p_a.write_bytes(bytes(buf_a))
            p_b.write_bytes(bytes(buf_b))

            mgr = RomSessionManager()
            sid_a, sess_a = mgr.open_image(p_a, pack, activate=True)
            sid_b, sess_b = mgr.open_image(p_b, pack, activate=True)
            self.assertEqual(len(mgr), 2)
            self.assertIs(mgr.active_session, sess_b)
            mgr.set_active(sid_a)
            self.assertIs(mgr.active_session, sess_a)

            # Cross-ROM compare by table name across different ROM IDs & scalings.
            mgr.set_compare_session(sid_a, sid_b)
            self.assertTrue(sess_a.has_compare)
            cmp_view = compute_view_matrix(sess_a, "a_ign", "compare")
            self.assertEqual(cmp_view, [[12.0, 14.0], [16.0, 18.0]])
            delta_view = compute_view_matrix(sess_a, "a_ign", "delta")
            self.assertEqual(delta_view, [[-2.0, -2.0], [-2.0, -2.0]])

            diffs = compute_diff_summary(sess_a, against="compare")
            diff_names = {d.name for d in diffs}
            self.assertIn("Main Ignition", diff_names)
            self.assertIn("Idle Target", diff_names)
            self.assertIn("Cruise Switch", diff_names)
            self.assertIn("DTC Mask", diff_names)

            # Cross-ROM copy: 3D (different scaling), 2D (+ X axis), Switch, BitwiseSwitch, mismatched shape.
            res_3d = mgr.copy_table(sid_b, sid_a, "b_ign_reloc")
            self.assertEqual(res_3d.cells_copied, 4)
            self.assertEqual(sess_a.read_table_matrix("a_ign"), [[12.0, 14.0], [16.0, 18.0]])

            res_2d = mgr.copy_table(sid_b, sid_a, "b_idle_reloc", copy_axes=True)
            self.assertEqual(res_2d.cells_copied, 3)
            self.assertEqual(res_2d.axes_copied, ("x",))
            self.assertEqual(sess_a.read_axis_values("a_idle", "x"), [25.0, 55.0, 85.0])

            res_sw = mgr.copy_table(sid_b, sid_a, "b_sw_reloc")
            self.assertEqual(res_sw.cells_copied, 1)
            self.assertEqual(sess_a.read_switch_state("a_sw")[0], "On")

            res_bw = mgr.copy_table(sid_b, sid_a, "b_bw_reloc")
            self.assertEqual(res_bw.cells_copied, 2)
            self.assertEqual(sess_a.read_bitwise_state("a_bw"), {"P0001": False, "P0002": True})

            res_boost = mgr.copy_table(sid_b, sid_a, "b_boost_small")
            self.assertEqual(res_boost.cells_copied, 4)
            self.assertTrue(any("shape mismatch" in w.lower() for w in res_boost.warnings))

            # Atomic Save & Save As + is_dirty lifecycle.
            self.assertTrue(sess_a.is_dirty)
            self.assertEqual(len(mgr.dirty_sessions()), 1)
            saved_p = sess_a.save()
            self.assertEqual(saved_p, p_a)
            self.assertFalse(sess_a.is_dirty)
            self.assertEqual(p_a.read_bytes(), bytes(sess_a.working))

            sess_a.write_table_cells("a_ign", {(0, 0): 20.0})
            self.assertTrue(sess_a.is_dirty)
            sess_a.undo()
            self.assertFalse(sess_a.is_dirty)

            p_a_copy = Path(td) / "rom_a_v2.bin"
            sess_a.write_table_cells("a_ign", {(0, 0): 22.0})
            out_v2 = sess_a.save_as(p_a_copy)
            self.assertEqual(out_v2.resolve(), p_a_copy.resolve())
            self.assertEqual(sess_a.source_path, p_a_copy.resolve())
            self.assertFalse(sess_a.is_dirty)
            self.assertEqual(p_a_copy.read_bytes()[0x10], 22)

            # Closing compare session automatically detaches compare link on ROM_A.
            mgr.close_session(sid_b)
            self.assertFalse(sess_a.has_compare)
            self.assertEqual(len(mgr), 1)

    def test_step0a2_adversarial_hardening(self) -> None:
        """Regression suite for all engine, checksum, ops, and session-manager hardening fixes."""
        import os
        import stat
        import struct
        from nulz.rom.checksums import (
            ChecksumError,
            recalculate_rom_definition_checksums,
            resolve_checksum_provider,
            verify_rom_definition_checksums,
        )
        from nulz.rom.defs import XmlChecksumDef
        from nulz.rom.manager import RomSessionManager, copy_table_between_sessions
        from nulz.rom.ops import compute_diff_summary, compute_view_matrix

        sub_reg = _subaru_checksum_registry()

        # 1. can_handle consistency & foreign-tag filter & topological ordering + overlap detection.
        unknown_algo = RomDefinition(
            rom_id=RomIdDef("UNK", 0, "UNK", file_size=0x40, checksum_module="unknown"),
            checksum_layout=None,
            tables=(),
            xml_checksums=(XmlChecksumDef(type="", start=0, end=0x3F, sum_loc=0x30, xor_loc=None),),
        )
        self.assertIsNone(resolve_checksum_provider(unknown_algo, registry=sub_reg))
        # Foreign tag under subarudbw must NOT be hijacked by Subaru32BitDenso.
        foreign_sub = RomDefinition(
            rom_id=RomIdDef("FSUB", 0, "FSUB", file_size=0x40, checksum_module="subarudbw"),
            checksum_layout=None,
            tables=(),
            xml_checksums=(
                XmlChecksumDef(type="foreign-algo", start=0x00, end=0x1F, sum_loc=0x1C),
                XmlChecksumDef(type="subarudbw", start=0x20, end=0x3F, sum_loc=0x3C),
            ),
        )
        fbuf = bytearray(0x40)
        struct.pack_into(">I", fbuf, 0x1C, 0xCAFEBABE)
        f_out = recalculate_rom_definition_checksums(bytes(fbuf), foreign_sub, registry=sub_reg)
        self.assertEqual(struct.unpack_from(">I", f_out, 0x1C)[0], 0xCAFEBABE)

        # Nested outer-first Subaru 32-bit regions must topologically sort inner before outer.
        nested_sub = RomDefinition(
            rom_id=RomIdDef("NSUB", 0, "NSUB", file_size=0x80),
            checksum_layout=None,
            tables=(),
            xml_checksums=(
                XmlChecksumDef(type="subarudbw", start=0x00, end=0x7F, sum_loc=0x48),
                XmlChecksumDef(type="subarudbw", start=0x20, end=0x3F, sum_loc=0x54),
            ),
        )
        nbuf = bytearray(0x80)
        struct.pack_into(">I", nbuf, 0x24, 0x11223344)
        nfixed = recalculate_rom_definition_checksums(bytes(nbuf), nested_sub, registry=sub_reg)
        nrep = verify_rom_definition_checksums(nfixed, nested_sub, registry=sub_reg)
        self.assertIsNotNone(nrep)
        assert nrep is not None
        self.assertTrue(nrep.valid)

        # Overlapping storage fields must raise ChecksumError.
        overlap_sub = RomDefinition(
            rom_id=RomIdDef("OSUB", 0, "OSUB", file_size=0x40),
            checksum_layout=None,
            tables=(),
            xml_checksums=(
                XmlChecksumDef(type="subarudbw", start=0x00, end=0x1F, sum_loc=0x1C),
                XmlChecksumDef(type="subarudbw", start=0x20, end=0x3F, sum_loc=0x1C),
            ),
        )
        with self.assertRaises(ChecksumError):
            verify_rom_definition_checksums(bytes(0x40), overlap_sub, registry=sub_reg)

        # 2. save() syncs recalculated checksums into working + preserves permissions & symlinks.
        cs_def = RomDefinition(
            rom_id=RomIdDef("SAV1", 0, "SAV1", file_size=0x40),
            checksum_layout=None,
            tables=(
                TableDef(
                    id="t1", type="1D", name="Scalar", category="Main", description="",
                    address=0x10, storage_type="uint8", endian="big", size_x=1, size_y=1,
                    scaling=ScalingDef(name="raw", units="deg", expression="x", to_raw="x"),
                ),
            ),
            xml_checksums=(XmlChecksumDef(type="subarudbw", start=0x00, end=0x3F, sum_loc=0x3C),),
        )
        init_cs = recalculate_rom_definition_checksums(b"SAV1" + bytes(0x3C), cs_def, registry=sub_reg)
        with tempfile.TemporaryDirectory() as td:
            real_f = Path(td) / "target.bin"
            real_f.write_bytes(init_cs)
            os.chmod(real_f, 0o644)
            sym_f = Path(td) / "link.bin"
            sym_f.symlink_to(real_f)

            s_save = RomSession(cs_def, init_cs, source_path=sym_f, checksum_registry=sub_reg)
            s_save.write_table_cells("t1", {(0, 0): 42.0})
            self.assertFalse(s_save.verify_checksums().valid)  # type: ignore[union-attr]
            s_save.save()
            self.assertTrue(sym_f.is_symlink())
            self.assertEqual(stat.S_IMODE(real_f.stat().st_mode), 0o644)
            self.assertEqual(bytes(s_save.working), real_f.read_bytes())
            self.assertTrue(s_save.verify_checksums().valid)  # type: ignore[union-attr]
            self.assertFalse(s_save.is_dirty)
            s_save.undo()
            self.assertTrue(s_save.is_dirty)
            self.assertEqual(bytes(s_save.working), init_cs)
            self.assertEqual(s_save.modified_byte_count(), 0)
            self.assertTrue(s_save.verify_checksums().valid)  # type: ignore[union-attr]
            s_save.redo()
            self.assertFalse(s_save.is_dirty)
            self.assertTrue(s_save.verify_checksums().valid)  # type: ignore[union-attr]
            # Reverting the sole edited table after save also restores checksum bytes to stock.
            self.assertTrue(s_save.revert_table("t1"))
            self.assertEqual(bytes(s_save.working), init_cs)
            self.assertEqual(s_save.modified_byte_count(), 0)
            self.assertTrue(s_save.verify_checksums().valid)  # type: ignore[union-attr]

        # 5. Cross-ROM unit alignment, mismatch rejection, atomic undo, duplicate names, bloblist, NaN diff, rename_session.
        sc_kpa = ScalingDef(name="kpa", units="kPa", expression="x", to_raw="x")
        sc_psi = ScalingDef(name="psi", units="psi", expression="x*0.145038", to_raw="x/0.145038")
        sc_deg = ScalingDef(name="deg", units="deg", expression="x", to_raw="x")
        sc_inv = ScalingDef(name="inv", units="ms", expression="1000/x", to_raw="1000/x")

        d_u1 = RomDefinition(
            rom_id=RomIdDef("U1", 0, "U1", file_size=0x80),
            checksum_layout=None,
            tables=(
                TableDef(
                    id="boost_u1", type="1D", name="Boost", category="Turbo", description="",
                    address=0x10, storage_type="uint8", endian="big", size_x=1, size_y=1,
                    scaling=sc_kpa, scalings=(sc_kpa, sc_psi),
                ),
                TableDef(
                    id="bank1", type="1D", name="Cam Map", category="VTC", description="",
                    address=0x14, storage_type="uint8", endian="big", size_x=1, size_y=1, scaling=sc_deg,
                ),
                TableDef(
                    id="bank2", type="1D", name="Cam Map", category="VTC", description="",
                    address=0x18, storage_type="uint8", endian="big", size_x=1, size_y=1, scaling=sc_deg,
                ),
                TableDef(
                    id="blob1", type="1D", name="Blob", category="Raw", description="",
                    address=0x20, storage_type="bloblist", endian="big", size_x=1, size_y=1,
                ),
                TableDef(
                    id="nan_t", type="1D", name="InvMap", category="Fuel", description="",
                    address=0x24, storage_type="uint8", endian="big", size_x=1, size_y=1, scaling=sc_inv,
                ),
                TableDef(
                    id="bw_u1", type="BitwiseSwitch", name="Flags", category="DTC", description="",
                    address=0x28, storage_type="uint8", endian="big", size_x=1, size_y=1,
                    bits=(BitDef("P0420", 0), BitDef("P0430", 1)),
                ),
                TableDef(
                    id="t2d_u1", type="2D", name="Curve", category="Idle", description="",
                    address=0x30, storage_type="uint8", endian="big", size_x=2, size_y=1,
                    scaling=sc_deg,
                    x_axis=AxisDef(
                        kind="rom", name="X", length=2, address=0x34,
                        storage_type="uint8", endian="big", scaling=sc_deg, static_values=(), scalings=(sc_deg,),
                    ),
                ),
            ),
        )
        d_u2 = RomDefinition(
            rom_id=RomIdDef("U2", 0, "U2", file_size=0x80),
            checksum_layout=None,
            tables=(
                TableDef(
                    id="boost_u2", type="1D", name="Boost", category="Turbo", description="",
                    address=0x10, storage_type="uint8", endian="big", size_x=1, size_y=1,
                    scaling=sc_kpa, scalings=(sc_kpa, sc_psi),
                ),
                TableDef(
                    id="bank1", type="1D", name="Cam Map", category="VTC", description="",
                    address=0x14, storage_type="uint8", endian="big", size_x=1, size_y=1, scaling=sc_deg,
                ),
                TableDef(
                    id="bank2", type="1D", name="Cam Map", category="VTC", description="",
                    address=0x18, storage_type="uint8", endian="big", size_x=1, size_y=1, scaling=sc_deg,
                ),
                TableDef(
                    id="nan_t2", type="1D", name="InvMap", category="Fuel", description="",
                    address=0x24, storage_type="uint8", endian="big", size_x=1, size_y=1, scaling=sc_inv,
                ),
                TableDef(
                    id="bw_u2", type="BitwiseSwitch", name="Flags", category="DTC", description="",
                    address=0x28, storage_type="uint8", endian="big", size_x=1, size_y=1,
                    bits=(BitDef("p0420", 0), BitDef("p0430", 1)),
                ),
                TableDef(
                    id="t2d_u2", type="2D", name="Curve", category="Idle", description="",
                    address=0x30, storage_type="uint8", endian="big", size_x=2, size_y=1,
                    scaling=sc_deg,
                    x_axis=AxisDef(
                        kind="rom", name="X", length=2, address=0x34,
                        storage_type="uint8", endian="big", scaling=sc_deg, static_values=(), scalings=(sc_deg,),
                    ),
                ),
            ),
        )
        bu1 = bytearray(0x80)
        bu1[0x10] = 100
        bu1[0x14] = 10
        bu1[0x18] = 20
        bu1[0x24] = 10   # 1000/10 = 100.0
        bu1[0x28] = 0x00
        bu1[0x30:0x32] = bytes([5, 6])
        bu1[0x34:0x36] = bytes([10, 20])
        bu2 = bytearray(bu1)
        bu2[0x14] = 15
        bu2[0x18] = 35   # Bank 2 differs by +15
        bu2[0x24] = 0    # 1000/0 -> NaN!
        bu2[0x28] = 0x03 # Both bits ON (lowercase names in U2)
        bu2[0x30:0x32] = bytes([7, 8])
        bu2[0x34:0x36] = bytes([15, 25])

        su1 = RomSession(d_u1, bytes(bu1))
        su2 = RomSession(d_u2, bytes(bu2))
        mgr = RomSessionManager()
        id1 = mgr.open_session(su1, label="u1.bin")
        id2 = mgr.open_session(su2, label="u2.bin")
        mgr.set_compare_session(id1, id2)

        # rename_session("") falls back to xmlid and updates compare_label on peer.
        self.assertEqual(mgr.rename_session(id2, "   "), "U2")
        self.assertIn("U2", su1.compare_label)

        # Unit alignment: U1 in psi vs U2 in kPa -> physically identical (delta == 0, copy preserves 100 kPa).
        su1.set_table_scaling("boost_u1", "psi")
        self.assertAlmostEqual(compute_view_matrix(su1, "boost_u1", "delta")[0][0], 0.0, places=4)  # type: ignore[arg-type]
        copy_table_between_sessions(su2, "boost_u2", su1, "boost_u1")
        self.assertEqual(su1.working[0x10], 100)

        # Raw vs engineering unit mismatch: rejected on copy, None on delta.
        su1.set_table_scaling("boost_u1", "raw")
        with self.assertRaises(ValueError):
            copy_table_between_sessions(su2, "boost_u2", su1, "boost_u1")
        self.assertEqual(compute_view_matrix(su1, "boost_u1", "delta"), [[None]])
        su1.set_table_scaling("boost_u1", 0)

        # Duplicate table names match by ID first (bank2 -> bank2, not bank1).
        self.assertEqual(compute_view_matrix(su1, "bank2", "compare"), [[35.0]])

        # Bloblist in primary does not crash compute_view_matrix.
        self.assertEqual(compute_view_matrix(su1, "blob1", "compare"), [[None]])

        # NaN vs finite and case-insensitive BitwiseSwitch detected in cross-ROM diff.
        diffs = {d.table_id: d for d in compute_diff_summary(su1, against="compare")}
        self.assertIn("nan_t", diffs)
        self.assertIn("bw_u1", diffs)
        self.assertEqual(diffs["bw_u1"].changed_cells, 2)

        # Atomic single-Undo copy for BitwiseSwitch (2 bits) and 2D table + X axis.
        d_before_bw = su1.undo_depth
        copy_table_between_sessions(su2, "bw_u2", su1, "bw_u1")
        self.assertEqual(su1.undo_depth, d_before_bw + 1)
        su1.undo()
        self.assertEqual(su1.working[0x28], 0x00)

        d_before_2d = su1.undo_depth
        copy_table_between_sessions(su2, "t2d_u2", su1, "t2d_u1", copy_axes=True)
        self.assertEqual(su1.undo_depth, d_before_2d + 1)
        self.assertEqual(list(su1.working[0x30:0x32]), [7, 8])
        self.assertEqual(list(su1.working[0x34:0x36]), [15, 25])
        su1.undo()
        self.assertEqual(list(su1.working[0x30:0x32]), [5, 6])
        self.assertEqual(list(su1.working[0x34:0x36]), [10, 20])

        # set_compare_session(None) clears compare cleanly; close_session does not wipe unrelated file compare.
        su1.compare_bytes = bytes(bu2)
        su1.compare_session = None
        su1.compare_label = "file.bin"
        mgr.close_session(id2)
        self.assertIsNotNone(su1.compare_bytes)
        su1.set_compare_session(None)
        self.assertFalse(su1.has_compare)
        self.assertIsNone(su1.compare_bytes)

    def test_step0a2_round2_hardening_invariants(self) -> None:
        """Regression tests for v14.5.2 hardening across checksums, scaling, table matching, and cross-ROM ops."""
        from nulz.rom.checksums import (
            ChecksumError,
            Subaru32BitDensoChecksumProvider,
            resolve_checksum_provider,
        )
        from nulz.rom.defs import XmlChecksumDef
        from nulz.rom.engine import (
            match_compatible_scaling,
            match_table_in_definition,
        )
        from nulz.rom.manager import RomSessionManager, copy_table_between_sessions
        from nulz.rom.ops import compute_diff_summary

        # 1. Subaru32BitDenso: explicit empty/invalid tableaddr or bad count raises ChecksumError (no 0xFFBA0 fallback).
        sub_prov = Subaru32BitDensoChecksumProvider()
        empty_tbl_def = RomDefinition(
            rom_id=RomIdDef("SUBE", 0, "SUBE", file_size=0x100000),
            checksum_layout=None,
            tables=(),
            xml_checksums=(XmlChecksumDef(type="subarudbw", extra=(("tableaddr", "0x100"), ("count", "4"))),),
        )
        sub_img = bytearray(0x100000)
        struct.pack_into(">II", sub_img, 0xFFBA0, 0x0, 0x100)  # sentinel trap at default tail
        with self.assertRaises(ChecksumError):
            sub_prov.verify(bytes(sub_img), empty_tbl_def)

        bad_cnt_def = RomDefinition(
            rom_id=RomIdDef("SUBC", 0, "SUBC", file_size=0x100000),
            checksum_layout=None,
            tables=(),
            xml_checksums=(XmlChecksumDef(type="subarudbw", extra=(("tableaddr", "0x100"), ("count", "abc"))),),
        )
        self.assertFalse(sub_prov.can_handle(bad_cnt_def))
        with self.assertRaises(ChecksumError):
            sub_prov.verify(bytes(sub_img), bad_cnt_def)

        # 2. match_table_in_definition never matches unrelated tables sharing an arbitrary id.
        d_id1 = RomDefinition(
            rom_id=RomIdDef("M1", 0, "M1", file_size=0x40),
            checksum_layout=None,
            tables=(TableDef(id="t1", type="1D", name="Ignition Timing", category="Ign", description="", address=0x10, storage_type="uint8", endian="big", size_x=1, size_y=1),),
        )
        d_id2 = RomDefinition(
            rom_id=RomIdDef("M2", 0, "M2", file_size=0x40),
            checksum_layout=None,
            tables=(TableDef(id="t1", type="1D", name="Target AFR", category="Fuel", description="", address=0x10, storage_type="uint8", endian="big", size_x=1, size_y=1),),
        )
        self.assertIsNone(match_table_in_definition(d_id1.tables[0], d_id2))

        # 3. match_compatible_scaling rejects percent-scaled (0.0%) vs non-percent-scaled (%) and keeps raw consistent.
        sc_pct_df = ScalingDef(name="p_df", units="%", expression="x/255", to_raw="x*255", format="0.0%")
        sc_pct_100 = ScalingDef(name="p_100", units="%", expression="x*100/255", to_raw="x*255/100", format="0.0")
        self.assertIsNone(match_compatible_scaling((sc_pct_100,), sc_pct_100, sc_pct_df))

        sc_deg_named_raw = ScalingDef(name="raw", units="deg", expression="x", to_raw="x")
        sc_deg_half = ScalingDef(name="deg", units="deg", expression="x*0.5", to_raw="x*2")
        s_raw1 = RomSession(
            RomDefinition(
                rom_id=RomIdDef("R1", 0, "R1", file_size=0x40),
                checksum_layout=None,
                tables=(TableDef(id="t", type="1D", name="T", category="C", description="", address=0x10, storage_type="uint8", endian="big", size_x=1, size_y=1, scaling=sc_deg_named_raw),),
            ),
            bytes(0x40),
        )
        s_raw2 = RomSession(
            RomDefinition(
                rom_id=RomIdDef("R2", 0, "R2", file_size=0x40),
                checksum_layout=None,
                tables=(TableDef(id="t", type="1D", name="T", category="C", description="", address=0x10, storage_type="uint8", endian="big", size_x=1, size_y=1, scaling=sc_deg_half),),
            ),
            bytes(0x40),
        )
        s_raw1.set_table_scaling("t", "raw")
        s_raw2.set_table_scaling("t", "raw")
        self.assertIsNotNone(
            match_compatible_scaling(
                s_raw1.table("t").available_scalings,
                s_raw1.active_scaling("t"),
                s_raw2.active_scaling("t"),
            )
        )

        # 4. Static source axis with multiple scalings does NOT corrupt target ROM axis when target is switched to psi.
        sc_kpa = ScalingDef(name="kpa", units="kPa", expression="x", to_raw="x")
        sc_psi = ScalingDef(name="psi", units="psi", expression="x*0.145038", to_raw="x/0.145038")
        d_st_src = RomDefinition(
            rom_id=RomIdDef("ST1", 0, "ST1", file_size=0x40),
            checksum_layout=None,
            tables=(
                TableDef(
                    id="c1", type="2D", name="Boost", category="Turbo", description="",
                    address=0x10, storage_type="uint8", endian="big", size_x=2, size_y=1,
                    scaling=sc_kpa,
                    x_axis=AxisDef(kind="static", name="X", length=2, address=None, storage_type=None, endian="big", scaling=sc_kpa, static_values=(100.0, 200.0), scalings=(sc_kpa, sc_psi)),
                ),
            ),
        )
        d_st_dst = RomDefinition(
            rom_id=RomIdDef("ST2", 0, "ST2", file_size=0x40),
            checksum_layout=None,
            tables=(
                TableDef(
                    id="c2", type="2D", name="Boost", category="Turbo", description="",
                    address=0x10, storage_type="uint8", endian="big", size_x=2, size_y=1,
                    scaling=sc_kpa,
                    x_axis=AxisDef(kind="rom", name="X", length=2, address=0x20, storage_type="uint16", endian="big", scaling=sc_kpa, static_values=(), scalings=(sc_kpa, sc_psi)),
                ),
            ),
        )
        b_dst = bytearray(0x40)
        struct.pack_into(">HH", b_dst, 0x20, 50, 80)
        s_st_src = RomSession(d_st_src, bytes(0x40))
        s_st_dst = RomSession(d_st_dst, bytes(b_dst))
        s_st_dst.set_axis_scaling("c2", "x", "psi")
        res_st = copy_table_between_sessions(s_st_src, "c1", s_st_dst, "c2", copy_axes=True)
        self.assertEqual(res_st.axes_copied, ())
        self.assertTrue(any("unit mismatch" in w for w in res_st.warnings))
        self.assertEqual(struct.unpack_from(">HH", s_st_dst.working, 0x20), (50, 80))

        # 5. Symmetric shape-mismatch diff + non-Switch bloblist diff + rename_session compare_path/revision sync.
        d_sm = RomDefinition(
            rom_id=RomIdDef("SM", 0, "SM", file_size=0x80),
            checksum_layout=None,
            tables=(
                TableDef(id="m", type="3D", name="Map", category="C", description="", address=0x10, storage_type="uint8", endian="big", size_x=2, size_y=2),
                TableDef(id="bl", type="1D", name="RawBlob", category="C", description="", address=0x40, storage_type="bloblist", endian="big", size_x=2, size_y=1),
            ),
        )
        d_bg = RomDefinition(
            rom_id=RomIdDef("BG", 0, "BG", file_size=0x80),
            checksum_layout=None,
            tables=(
                TableDef(id="m", type="3D", name="Map", category="C", description="", address=0x10, storage_type="uint8", endian="big", size_x=4, size_y=4),
                TableDef(id="bl", type="1D", name="RawBlob", category="C", description="", address=0x40, storage_type="bloblist", endian="big", size_x=2, size_y=1),
            ),
        )
        b_sm = bytearray(0x80)
        b_bg = bytearray(0x80)
        b_bg[0x40] = 0xAA
        s_sm = RomSession(d_sm, bytes(b_sm))
        s_bg = RomSession(d_bg, bytes(b_bg))
        s_sm.set_compare_session(s_bg)
        s_bg.set_compare_session(s_sm)
        diff_sm = {d.table_id: d for d in compute_diff_summary(s_sm, against="compare")}
        diff_bg = {d.table_id: d for d in compute_diff_summary(s_bg, against="compare")}
        self.assertEqual(diff_sm["m"].changed_cells, 12)
        self.assertEqual(diff_bg["m"].changed_cells, 12)
        self.assertIn("bl", diff_sm)

        # 6. Axis-only copy reports cells_copied == 0; rename_session updates compare_path & bumps peer revision.
        with tempfile.TemporaryDirectory() as td:
            pa = Path(td) / "a.bin"
            pb = Path(td) / "b.bin"
            pb2 = Path(td) / "b2.bin"
            pa.write_bytes(bytes(b_sm))
            pb.write_bytes(bytes(b_bg))
            sa = RomSession(d_sm, bytes(b_sm), source_path=pa)
            sb = RomSession(d_bg, bytes(b_bg), source_path=pb)
            mgr = RomSessionManager()
            ida = mgr.open_session(sa)
            idb = mgr.open_session(sb)
            mgr.set_compare_session(ida, idb)
            rev_before = sa.revision
            sb.save_as(pb2)
            mgr.rename_session(idb, pb2.name)
            self.assertEqual(sa.compare_path, pb2.resolve())
            self.assertNotIn("*", sa.compare_label)
            self.assertGreater(sa.revision, rev_before)

        # Mirror-only BitwiseSwitch update returns non-zero count.
        d_bw_m = RomDefinition(
            rom_id=RomIdDef("BWM", 0, "BWM", file_size=0x40),
            checksum_layout=None,
            tables=(
                TableDef(
                    id="bwm", type="BitwiseSwitch", name="Flags", category="C", description="",
                    address=0x10, storage_type="uint8", endian="big", size_x=1, size_y=1,
                    mirrors=(0x14,), bits=(BitDef("B0", 0),),
                ),
            ),
        )
        bbw = bytearray(0x40)
        bbw[0x10] = 0x01
        bbw[0x14] = 0x00  # diverged mirror
        s_bwm = RomSession(d_bw_m, bytes(bbw))
        self.assertEqual(s_bwm.write_bitwise_bits("bwm", {"B0": True}), 1)
        self.assertEqual(s_bwm.working[0x14], 0x01)

    def test_v1453_save_redo_short_term_subaru_and_manager_reuse(self) -> None:
        import tempfile
        from pathlib import Path
        from nulz.rom.checksums import (
            ChecksumError,
            Subaru32BitDensoChecksumProvider,
            recalculate_rom_definition_checksums,
        )
        from nulz.rom.defs import RomDefinitionPack, XmlChecksumDef
        from nulz.rom.manager import RomSessionManager

        # 1. save_as() after undo clears stale redo stack so redo/undo cannot corrupt checksums.
        sub_reg = _subaru_checksum_registry()
        d_cs = RomDefinition(
            rom_id=RomIdDef("SUBS", 0, "SUBS", file_size=0x40),
            checksum_layout=None,
            tables=(
                TableDef(id="t1", type="1D", name="T1", category="C", description="", address=0x08, storage_type="uint8", endian="big", size_x=1, size_y=1),
                TableDef(id="t2", type="1D", name="T2", category="C", description="", address=0x09, storage_type="uint8", endian="big", size_x=1, size_y=1),
            ),
            xml_checksums=(XmlChecksumDef(type="subarudbw", start=0x00, end=0x3F, sum_loc=0x3C),),
        )
        stock_cs = recalculate_rom_definition_checksums(bytes(b"SUBS" + bytes(0x3C)), d_cs, registry=sub_reg)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "cs.bin"
            p.write_bytes(stock_cs)
            s = RomSession(d_cs, stock_cs, source_path=p, checksum_registry=sub_reg)
            s.write_table_cells("t1", {(0, 0): 10.0})
            s.write_table_cells("t2", {(0, 0): 20.0})
            s.save_as(p)
            self.assertIsNotNone(s.undo())
            self.assertTrue(s.can_redo)
            s.save_as(p)
            self.assertFalse(s.can_redo)
            self.assertFalse(s.is_dirty)
            self.assertTrue(s.verify_checksums().valid)  # type: ignore[union-attr]
            # Final undo returns cleanly to stock with valid stock checksums.
            self.assertIsNotNone(s.undo())
            self.assertEqual(bytes(s.working), stock_cs)
            self.assertEqual(s.modified_byte_count(), 0)
            self.assertTrue(s.verify_checksums().valid)  # type: ignore[union-attr]

            # 2. undo_short_term() after save_as() restores save-synced checksum bytes to stock.
            s2 = RomSession(d_cs, stock_cs, source_path=p, checksum_registry=sub_reg)
            s2.write_table_cells("t1", {(0, 0): 33.0})
            s2.save_as(p)
            self.assertTrue(s2.undo_short_term("t1"))
            self.assertEqual(s2.modified_table_counts(), {})
            self.assertEqual(s2.modified_byte_count(), 0)
            self.assertEqual(bytes(s2.working), stock_cs)
            self.assertTrue(s2.verify_checksums().valid)  # type: ignore[union-attr]

        # 3. Subaru 32-bit rejects empty/whitespace tableaddr and invalid count even without tableaddr.
        prov = Subaru32BitDensoChecksumProvider()
        for extra in (
            (("tableaddr", ""),),
            (("tableaddr", "   "),),
            (("count", "abc"),),
            (("count", ""),),
            (("count", "0"),),
        ):
            d_bad = RomDefinition(
                rom_id=RomIdDef("SUBBAD", 0, "SUBBAD", file_size=0x80000),
                checksum_layout=None,
                tables=(),
                xml_checksums=(XmlChecksumDef(type="subarudbw", extra=extra),),
            )
            self.assertFalse(prov.can_handle(d_bad), msg=f"extra={extra}")
            with self.assertRaises(ChecksumError):
                prov.verify(bytes(0x80000), d_bad)

        # 4. RomSessionManager.open_image(reuse_existing=True) matches exact RomDefinition across multiple entries.
        d_a1 = RomDefinition(
            rom_id=RomIdDef("DA", 0, "DA", file_size=0x40),
            checksum_layout=None,
            tables=(TableDef(id="t1", type="1D", name="T1", category="C", description="", address=0x10, storage_type="uint8", endian="big", size_x=1, size_y=1),),
        )
        d_a2 = RomDefinition(
            rom_id=RomIdDef("DA", 0, "DA", file_size=0x40),
            checksum_layout=None,
            tables=(TableDef(id="t2", type="1D", name="T2", category="C", description="", address=0x14, storage_type="uint8", endian="big", size_x=1, size_y=1),),
        )
        d_b = RomDefinition(
            rom_id=RomIdDef("DB", 0, "DB", file_size=0x40),
            checksum_layout=None,
            tables=(),
        )
        pack = RomDefinitionPack(schema_version=1, source_path=None, roms=(d_a1, d_b))
        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "same.bin"
            img.write_bytes(b"DA" + bytes(0x3E))
            mgr = RomSessionManager()
            sid_a1, _ = mgr.open_image(img, pack, definition=d_a1, reuse_existing=True)
            sid_b, _ = mgr.open_image(img, pack, definition=d_b, reuse_existing=True)
            sid_b2, _ = mgr.open_image(img, pack, definition=d_b, reuse_existing=True)
            self.assertEqual(sid_b2, sid_b)
            self.assertEqual(len(mgr), 2)
            sid_a2, s_a2 = mgr.open_image(img, pack, definition=d_a2, reuse_existing=True)
            self.assertNotEqual(sid_a2, sid_a1)
            self.assertEqual(s_a2.definition, d_a2)
            self.assertEqual(len(mgr), 3)

    def test_multi_segment_switch_json_atomic_io_undo_redo_and_diff(self) -> None:
        """Multi-segment Switch patches disjoint ROM regions atomically with clean Undo/Redo and diff tracking."""
        from nulz.rom.defs import parse_definition_pack_document
        from nulz.rom.manager import copy_table_between_sessions

        desc_addr = 0x0100
        attr_addr = 0x0240
        enabled_desc = bytes.fromhex("01 02 03 04 05 06 07 08 09 0A 0B 0C")
        enabled_attr = bytes.fromhex("AA 55")
        disabled_desc = bytes(12)
        disabled_attr = bytes.fromhex("00 00")

        pack_doc = {
            "schema_version": 1,
            "roms": [
                {
                    "rom_id": {
                        "xmlid": "SYNTH_MSW",
                        "internal_id_address": 0x0010,
                        "internal_id_string": "SYNTH_MSW",
                        "file_size": 0x400,
                    },
                    "tables": [
                        {
                            "id": "dtc-p0420",
                            "type": "Switch",
                            "name": "P0420 Catalyst Efficiency DTC",
                            "category": "Diagnostics",
                            "storage_type": "bloblist",
                            "endian": "big",
                            "size_x": 1,
                            "size_y": 1,
                            "states": [
                                {
                                    "name": "Enabled",
                                    "segments": [
                                        {"address": desc_addr, "data": enabled_desc.hex()},
                                        {"address": attr_addr, "data": enabled_attr.hex()},
                                    ],
                                },
                                {
                                    "name": "Disabled",
                                    "segments": [
                                        {"address": desc_addr, "data": disabled_desc.hex()},
                                        {"address": attr_addr, "data": disabled_attr.hex()},
                                    ],
                                },
                            ],
                        }
                    ],
                }
            ],
        }
        pack = parse_definition_pack_document(pack_doc)
        rom_def = pack.by_id("SYNTH_MSW")
        assert rom_def is not None
        sw = rom_def.table_by_id("dtc-p0420")
        assert sw is not None
        self.assertTrue(sw.is_multi_segment_switch)
        self.assertEqual(sw.address, desc_addr)
        self.assertEqual(sw.byte_length, 14)
        self.assertEqual(sw.switch_regions, ((desc_addr, 12), (attr_addr, 2)))

        stock = bytearray(0x400)
        stock[0x0010 : 0x0010 + 9] = b"SYNTH_MSW"
        stock[desc_addr : desc_addr + 12] = enabled_desc
        stock[attr_addr : attr_addr + 2] = enabled_attr
        # Sentinel bytes between and around segments must remain completely untouched.
        stock[desc_addr + 12 : desc_addr + 16] = b"\xDE\xAD\xBE\xEF"
        stock[attr_addr - 2 : attr_addr] = b"\xCA\xFE"
        stock[attr_addr + 2 : attr_addr + 4] = b"\xBA\xBE"

        sess = RomSession(rom_def, bytes(stock))
        state_name, raw = sess.read_switch_state(sw.id)
        self.assertEqual(state_name, "Enabled")
        self.assertEqual(raw, enabled_desc + enabled_attr)
        self.assertEqual(sess.read_table_raw_bytes(sw.id), enabled_desc + enabled_attr)
        self.assertFalse(sess.is_table_modified(sw.id))
        self.assertEqual(sess.modified_table_counts(), {})

        # Single atomic write updates both disjoint regions in ONE transaction.
        tx_events: list[tuple[str, int]] = []
        sess.add_transaction_listener(lambda tx, kind: tx_events.append((kind, len(tx.changes))))
        self.assertTrue(sess.write_switch_state(sw.id, "Disabled"))
        self.assertEqual(tx_events, [("commit", 2)])
        self.assertEqual(sess.undo_depth, 1)
        self.assertEqual(bytes(sess.working[desc_addr : desc_addr + 12]), disabled_desc)
        self.assertEqual(bytes(sess.working[attr_addr : attr_addr + 2]), disabled_attr)
        self.assertEqual(bytes(sess.working[desc_addr + 12 : desc_addr + 16]), b"\xDE\xAD\xBE\xEF")
        self.assertEqual(bytes(sess.working[attr_addr - 2 : attr_addr]), b"\xCA\xFE")
        self.assertEqual(bytes(sess.working[attr_addr + 2 : attr_addr + 4]), b"\xBA\xBE")

        self.assertEqual(sess.read_switch_state(sw.id), ("Disabled", disabled_desc + disabled_attr))
        self.assertTrue(sess.is_table_modified(sw.id))
        self.assertEqual(sess.modified_cells(sw.id), {(0, 0)})
        self.assertEqual(sess.modified_table_counts(), {sw.id: 1})
        diffs = compute_diff_summary(sess, against="stock")
        self.assertEqual(len(diffs), 1)
        self.assertEqual(diffs[0].table_id, sw.id)
        self.assertEqual(diffs[0].changed_cells, 1)

        # No-op repeat write returns False and does not push a duplicate undo frame.
        self.assertFalse(sess.write_switch_state(sw.id, "Disabled"))
        self.assertEqual(sess.undo_depth, 1)

        # Single Undo restores BOTH segments atomically.
        undone = sess.undo()
        self.assertIsNotNone(undone)
        self.assertEqual(sess.read_switch_state(sw.id)[0], "Enabled")
        self.assertEqual(bytes(sess.working), bytes(stock))
        self.assertFalse(sess.is_table_modified(sw.id))
        self.assertEqual(compute_diff_summary(sess, against="stock"), [])

        # Single Redo re-applies BOTH segments atomically.
        redone = sess.redo()
        self.assertIsNotNone(redone)
        self.assertEqual(sess.read_switch_state(sw.id)[0], "Disabled")
        self.assertTrue(sess.is_table_modified(sw.id))

        # Revert table and short-term undo restore both segments cleanly.
        self.assertTrue(sess.revert_table(sw.id))
        self.assertEqual(sess.read_switch_state(sw.id)[0], "Enabled")
        self.assertFalse(sess.is_table_modified(sw.id))
        self.assertTrue(sess.write_switch_state(sw.id, "Disabled"))
        self.assertTrue(sess.undo_short_term(sw.id))
        self.assertEqual(sess.read_switch_state(sw.id)[0], "Enabled")

        # Partial divergence (only second segment changed) reports unknown state + modified.
        sess.working[attr_addr] ^= 0x01
        sess._bump_revision()
        self.assertIsNone(sess.read_switch_state(sw.id)[0])
        self.assertTrue(sess.is_table_modified(sw.id))
        self.assertEqual(len(compute_diff_summary(sess, against="stock")), 1)
        self.assertTrue(sess.revert_selection(sw.id, [(0, 0)]))
        self.assertEqual(sess.read_switch_state(sw.id)[0], "Enabled")

        # Cross-ROM copy_table works cleanly between two multi-segment switch tables.
        sess_b = RomSession(rom_def, bytes(stock))
        self.assertTrue(sess.write_switch_state(sw.id, "Disabled"))
        copy_res = copy_table_between_sessions(sess, sw.id, sess_b, sw.id)
        self.assertEqual(copy_res.cells_copied, 1)
        self.assertEqual(sess_b.read_switch_state(sw.id)[0], "Disabled")

        # Validation rejects overlapping segments, mismatched segment layouts, and mixed states.
        bad_overlap = {
            **pack_doc,
            "roms": [
                {
                    **pack_doc["roms"][0],
                    "tables": [
                        {
                            "id": "bad1",
                            "type": "Switch",
                            "name": "Overlap",
                            "storage_type": "bloblist",
                            "states": [
                                {
                                    "name": "A",
                                    "segments": [
                                        {"address": 0x100, "data": "01020304"},
                                        {"address": 0x102, "data": "AA"},
                                    ],
                                }
                            ],
                        }
                    ],
                }
            ],
        }
        with self.assertRaises(ValueError):
            parse_definition_pack_document(bad_overlap)

        bad_mismatch = {
            **pack_doc,
            "roms": [
                {
                    **pack_doc["roms"][0],
                    "tables": [
                        {
                            "id": "bad2",
                            "type": "Switch",
                            "name": "Mismatch",
                            "storage_type": "bloblist",
                            "states": [
                                {
                                    "name": "A",
                                    "segments": [{"address": 0x100, "data": "0102"}],
                                },
                                {
                                    "name": "B",
                                    "segments": [{"address": 0x104, "data": "0304"}],
                                },
                            ],
                        }
                    ],
                }
            ],
        }
        with self.assertRaises(ValueError):
            parse_definition_pack_document(bad_mismatch)

        bad_mixed = {
            **pack_doc,
            "roms": [
                {
                    **pack_doc["roms"][0],
                    "tables": [
                        {
                            "id": "bad3",
                            "type": "Switch",
                            "name": "Mixed",
                            "address": 0x100,
                            "storage_type": "bloblist",
                            "states": [
                                {
                                    "name": "A",
                                    "segments": [{"address": 0x100, "data": "0102"}],
                                },
                                {"name": "B", "data_hex": "0304"},
                            ],
                        }
                    ],
                }
            ],
        }
        with self.assertRaises(ValueError):
            parse_definition_pack_document(bad_mixed)

        # Multi-segment switch rejects mirrors, and non-Switch tables reject state segments.
        bad_mirrors = {
            **pack_doc,
            "roms": [
                {
                    **pack_doc["roms"][0],
                    "tables": [
                        {
                            "id": "bad4",
                            "type": "Switch",
                            "name": "MirroredMultiSeg",
                            "storage_type": "bloblist",
                            "mirrors": [0x300],
                            "states": [
                                {
                                    "name": "A",
                                    "segments": [
                                        {"address": 0x100, "data": "0102"},
                                        {"address": 0x200, "data": "0304"},
                                    ],
                                }
                            ],
                        }
                    ],
                }
            ],
        }
        with self.assertRaises(ValueError):
            parse_definition_pack_document(bad_mirrors)

        bad_non_switch = {
            **pack_doc,
            "roms": [
                {
                    **pack_doc["roms"][0],
                    "tables": [
                        {
                            "id": "bad5",
                            "type": "1D",
                            "name": "NonSwitchSegments",
                            "address": 0x100,
                            "storage_type": "uint8",
                            "states": [
                                {
                                    "name": "A",
                                    "segments": [{"address": 0x100, "data": "01"}],
                                }
                            ],
                        }
                    ],
                }
            ],
        }
        with self.assertRaises(ValueError):
            parse_definition_pack_document(bad_non_switch)

        # Direct TableDef construction: write_switch_state rejects partially overlapping segments
        # and capture_short_term_baseline rejects out-of-bounds segment ranges.
        from nulz.rom.defs import RomDefinition, RomIdDef, SwitchStateDef, TableDef

        overlap_tbl = TableDef(
            id="ov-sw",
            type="Switch",
            name="OverlapDirect",
            category="Test",
            description="",
            address=0x100,
            storage_type="bloblist",
            endian="big",
            size_x=1,
            size_y=1,
            states=(
                SwitchStateDef(
                    name="On",
                    data=b"\x01\x02\x03\x04\xAA\xBB",
                    segments=((0x100, b"\x01\x02\x03\x04"), (0x102, b"\xAA\xBB")),
                ),
            ),
        )
        oob_tbl = TableDef(
            id="oob-sw",
            type="Switch",
            name="OobDirect",
            category="Test",
            description="",
            address=0x100,
            storage_type="bloblist",
            endian="big",
            size_x=1,
            size_y=1,
            states=(
                SwitchStateDef(
                    name="On",
                    data=b"\x01\x02\x03\x04",
                    segments=((0x100, b"\x01\x02"), (0x3FF, b"\x03\x04")),
                ),
            ),
        )
        direct_def = RomDefinition(
            rom_id=RomIdDef(
                xmlid="DIRECT_MSW",
                internal_id_address=0,
                internal_id_string="",
                file_size=0x400,
            ),
            checksum_layout=None,
            tables=(overlap_tbl, oob_tbl),
        )
        direct_sess = RomSession(direct_def, bytes(stock))
        with self.assertRaises(ValueError):
            direct_sess.write_switch_state("ov-sw", "On")
        with self.assertRaises(IndexError):
            direct_sess.capture_short_term_baseline("oob-sw")


if __name__ == "__main__":
    unittest.main()
