"""Toolkit-free unit tests for the offline ROM calibration engine (#223)."""

from __future__ import annotations

import ast
import math
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path

from nulz.rom import (
    BitDef,
    MirrorParityError,
    NativeJsonProvider,
    RomDefinition,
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
    verify_checksums,
)
from tests._rom_engine_helpers import (
    _LITTLE_ENDIAN_FLOAT_XML,
    _SUBARU_STYLE_MULTI_XML,
    ROOT,
    _build_synthetic_fixture,
)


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
                elif isinstance(node, ast.ImportFrom) and node.module is not None:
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
            assert synth.checksum_layout is not None
            self.assertEqual(synth.checksum_layout.key, "synth_dual_domain")

            tbl = synth.table_by_name("Main Timing Target")
            self.assertIsNotNone(tbl)
            assert tbl is not None
            self.assertEqual(tbl.type, "3D")
            self.assertEqual(tbl.rows, 8)
            self.assertEqual(tbl.cols, 8)
            self.assertIsNotNone(tbl.x_axis)
            self.assertIsNotNone(tbl.y_axis)
            assert tbl.x_axis is not None and tbl.y_axis is not None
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
            for idx, (a, b) in enumerate(zip(session.stock_bytes, exported, strict=True))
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
        assert masked_tbl is not None and masked_tbl.bit_mask is not None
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
        assert bw.bits is not None
        first_bit = bw.bits[0].name
        orig_bits = session.read_bitwise_state(bw.id)
        session.write_bitwise_bit(bw.id, first_bit, not orig_bits[first_bit])
        self.assertEqual(session.read_bitwise_state(bw.id)[first_bit], not orig_bits[first_bit])
        session.undo()
        self.assertEqual(session.read_bitwise_state(bw.id), orig_bits)

    def test_mismatch_warning_is_non_destructive(self):
        wrong_def = self.pack.by_id("SYNTH02")
        assert wrong_def is not None
        session = RomSession.open_image(self.synth_stock, self.pack, definition=wrong_def)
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
        session.write_table_cells(tbl.id, {(0, 0): 0.0, (0, 4): 20.0, (4, 0): 10.0, (4, 4): 30.0})
        interpolate_2d(session, tbl.id, [(r, c) for r in range(5) for c in range(5)])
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
        session.write_table_cells(tbl.id, {(0, 0): 5.0, (0, 1): 6.5, (1, 0): 7.0, (1, 1): 8.5})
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
            session = RomSession.open_image(bad_path, self.pack, checksum_registry=self.cs_registry)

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
            with self.subTest(expr=expr[:40]), self.assertRaises((ValueError, OverflowError)):
                eval_scaling_expr(expr, 5.0)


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
      <table type="X Axis" name="Engine Load" storagetype="uint8"
             storageaddress="0x0040" sizex="8">
        <scaling units="%" expression="x" to_byte="x" format="0.0"/>
      </table>
      <table type="Y Axis" name="Engine Speed" storagetype="uint8"
             storageaddress="0x0050" sizey="8">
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
        self.assertAlmostEqual(
            struct.unpack_from(">f", session.working, 0x0040 + 20)[0], 1.25, places=5
        )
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

        # 2) 2D table with flipy -> flipx + Metric/Imperial scaling switch on table & axis.
        comp = rom_def.table_by_name("Coolant Comp")
        assert comp is not None
        self.assertEqual(comp.userlevel, 4)
        self.assertEqual(session.read_axis_values(comp.id, "x"), [60.0, 40.0, 20.0, 0.0])
        self.assertEqual(session.read_table_matrix(comp.id), [[70.0, 50.0, 30.0, 10.0]])
        session.set_table_scaling(comp.id, "degF")
        session.set_axis_scaling(comp.id, "x", "degF")
        self.assertAlmostEqual(session.read_cell(comp.id, 0, 3), 50.0, places=2)  # 10 C = 50 F
        self.assertAlmostEqual(
            float(session.read_axis_values(comp.id, "x")[3]), 32.0, places=2
        )  # 0 C = 32 F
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

        # 5) Little-endian float scalar round-trip (explicit <endian>little</endian> ROM).
        le_pack = parse_romraider_xml(_LITTLE_ENDIAN_FLOAT_XML)
        le_rom = le_pack.by_id("LETEST01")
        assert le_rom is not None
        self.assertEqual(le_rom.rom_id.endian, "little")
        le_buf = bytearray(512)
        le_buf[0x0008 : 0x0008 + 8] = b"LETEST01"
        struct.pack_into("<f", le_buf, 0x00C0, 12.5)
        self.assertTrue(le_rom.match_image(le_buf))
        le_session = RomSession(le_rom, bytes(le_buf))
        le_tbl = le_rom.table_by_name("Little Endian Float Scalar")
        assert le_tbl is not None
        self.assertEqual(le_tbl.endian, "little")
        self.assertAlmostEqual(le_session.read_cell(le_tbl.id, 0, 0), 25.0, places=4)
        le_session.write_table_cells(le_tbl.id, {(0, 0): 30.5})
        self.assertAlmostEqual(
            struct.unpack_from("<f", le_session.working, 0x00C0)[0], 15.25, places=4
        )
        with self.assertRaises(ValueError):
            le_session.write_table_cells(le_tbl.id, {(0, 0): float("nan")})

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
          <rom base="DOES_NOT_EXIST">
            <romid><xmlid>A</xmlid><internalidaddress>0</internalidaddress>
            <internalidstring>A</internalidstring></romid>
          </rom>
        </roms>"""
        with self.assertRaises(ValueError):
            parse_romraider_xml(missing_base)

        xxe = """<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "boom">]><roms/>"""
        with self.assertRaises(ValueError):
            parse_romraider_xml(xxe)

        neg_addr = """<roms><rom>
          <romid><xmlid>N</xmlid><internalidaddress>0</internalidaddress>
          <internalidstring>N</internalidstring></romid>
          <table name="Bad" type="1D" storageaddress="-0x10" storagetype="uint8"/>
        </rom></roms>"""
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
    <romid>
      <xmlid>C1</xmlid><internalidaddress>0000</internalidaddress>
      <internalidstring>C1</internalidstring>
    </romid>
    <!-- Swapped child axes (RPM then Load) omit type, plus Load shrinks sizex 4->3 -->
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

        # 1) B2's <rom><scalingbase> override survived through C1 (not clobbered by global).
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

        # 3) Unnamed 2D child axis inherited parent Y Axis; raw 0 in 1000/x yields NaN safely.
        m2 = rom_def.table_by_name("Map2D")
        assert m2 is not None and m2.x_axis is not None
        self.assertEqual(m2.x_axis.name, "Temp")
        self.assertEqual(m2.x_axis.address, 0x50)
        self.assertTrue(m2.x_axis.is_editable)

        # 4) ROM axis without storagetype defaults to uint8; 1D is 1x1; hex paste/math works.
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

    def test_romraider_float_endian_unspecified_vs_explicit_memmodel_and_romid(self):
        # 1) Unspecified ROM/memmodel endian (classic 32-bit RomRaider definition style):
        #    storagetype="float" with endian="little" (tables, axes, scalingbase) must read
        #    and write as BIG_ENDIAN, while integer tables still honor endian="little".
        unspec_xml = """<?xml version="1.0" encoding="UTF-8"?>
<roms>
  <scalingbase name="LegacyFloat" units="RPM" expression="x" to_byte="x" format="0"
               storagetype="float" endian="little"/>
  <rom>
    <romid>
      <xmlid>BASE32</xmlid>
      <memmodel>SH7055</memmodel>
      <filesize>256</filesize>
    </romid>
    <table name="Rev Limit" type="2D" category="Limits" storagetype="float"
           endian="little" sizey="2">
      <scaling units="RPM" expression="x" to_byte="x" format="0"/>
      <table type="Static Y Axis" sizey="2">
        <data>On</data><data>Off</data>
      </table>
    </table>
    <table name="Injector Flow Scaling" type="1D" category="Fueling">
      <scaling base="LegacyFloat"/>
    </table>
    <table name="Map3D" type="3D" category="Fueling" storagetype="uint16"
           endian="big" sizex="2" sizey="2">
      <scaling units="raw" expression="x" to_byte="x" format="0"/>
      <table type="X Axis" name="Load" storagetype="float" endian="little" sizex="2">
        <scaling units="g/rev" expression="x" to_byte="x" format="0.00"/>
      </table>
      <table type="Y Axis" name="RPM" storagetype="float" endian="little" sizey="2">
        <scaling units="RPM" expression="x" to_byte="x" format="0"/>
      </table>
    </table>
    <table name="LittleInt16" type="2D" category="Misc" storagetype="uint16"
           endian="little" sizex="2">
      <scaling units="raw" expression="x" to_byte="x" format="0"/>
      <table type="X Axis" name="FloatUnderLEInt" storagetype="float" sizex="2">
        <scaling units="V" expression="x" to_byte="x" format="0.00"/>
      </table>
    </table>
  </rom>
  <rom base="BASE32">
    <romid>
      <xmlid>SH7058_UNSPEC</xmlid>
      <internalidaddress>0000</internalidaddress>
      <internalidstring>UNSP</internalidstring>
      <memmodel>SH7058</memmodel>
    </romid>
    <table name="Rev Limit" storageaddress="0x0010"/>
    <table name="Injector Flow Scaling" storageaddress="0x0020"/>
    <table name="Map3D" storageaddress="0x0030">
      <table type="X Axis" storageaddress="0x0040"/>
      <table type="Y Axis" storageaddress="0x0048"/>
    </table>
    <table name="LittleInt16" storageaddress="0x0060">
      <table type="X Axis" storageaddress="0x0068"/>
    </table>
  </rom>
  <rom>
    <romid>
      <xmlid>EMPTY_ATTR</xmlid>
      <internalidaddress>0000</internalidaddress>
      <internalidstring>EMPT</internalidstring>
      <memmodel endian="">SH7058</memmodel>
      <filesize>64</filesize>
    </romid>
    <table name="FloatEmptyAttr" type="1D" storageaddress="0x0010"
           storagetype="float" endian="little">
      <scaling units="RPM" expression="x" to_byte="x" format="0"/>
    </table>
  </rom>
  <rom>
    <romid>
      <xmlid>BAD_ATTR</xmlid>
      <internalidaddress>0000</internalidaddress>
      <internalidstring>BADA</internalidstring>
      <memmodel endian="bogus">SH7058</memmodel>
      <filesize>64</filesize>
    </romid>
    <table name="FloatBadAttr" type="1D" storageaddress="0x0010"
           storagetype="float" endian="little">
      <scaling units="RPM" expression="x" to_byte="x" format="0"/>
    </table>
  </rom>
</roms>
"""
        pack = parse_romraider_xml(unspec_xml)
        rom = pack.by_id("SH7058_UNSPEC")
        assert rom is not None
        self.assertEqual(rom.rom_id.endian, "big")

        rev = rom.table_by_name("Rev Limit")
        inj = rom.table_by_name("Injector Flow Scaling")
        m3d = rom.table_by_name("Map3D")
        lint = rom.table_by_name("LittleInt16")
        assert rev is not None and inj is not None and m3d is not None and lint is not None
        assert m3d.x_axis is not None and m3d.y_axis is not None and lint.x_axis is not None
        self.assertEqual(rev.endian, "big")
        self.assertEqual(inj.endian, "big")
        self.assertEqual(m3d.endian, "big")
        self.assertEqual(m3d.x_axis.endian, "big")
        self.assertEqual(m3d.y_axis.endian, "big")
        self.assertEqual(lint.endian, "little")
        self.assertEqual(lint.x_axis.endian, "big")

        buf = bytearray(256)
        buf[0:4] = b"UNSP"
        struct.pack_into(">2f", buf, 0x0010, 6200.0, 6100.0)
        struct.pack_into(">f", buf, 0x0020, 11023.0)
        struct.pack_into(">4H", buf, 0x0030, 100, 200, 300, 400)
        struct.pack_into(">2f", buf, 0x0040, 0.5, 1.25)
        struct.pack_into(">2f", buf, 0x0048, 2000.0, 6000.0)
        struct.pack_into("<2H", buf, 0x0060, 0x1234, 0x5678)
        struct.pack_into(">2f", buf, 0x0068, 1.5, 4.5)

        sess = RomSession(rom, bytes(buf))
        self.assertEqual(sess.read_table_matrix(rev.id), [[6200.0, 6100.0]])
        self.assertAlmostEqual(sess.read_cell(inj.id, 0, 0), 11023.0, places=3)
        self.assertEqual(sess.read_axis_values(m3d.id, "x"), [0.5, 1.25])
        self.assertEqual(sess.read_axis_values(m3d.id, "y"), [2000.0, 6000.0])
        self.assertEqual(sess.read_table_matrix(lint.id), [[float(0x1234), float(0x5678)]])
        self.assertEqual(sess.read_axis_values(lint.id, "x"), [1.5, 4.5])

        # Writes on unspecified-endian float tables and axes must emit big-endian bytes (>f),
        # while integer endian="little" still emits little-endian bytes (<H).
        sess.write_table_cells(rev.id, {(0, 0): 6800.0})
        self.assertEqual(bytes(sess.working[0x0010:0x0014]), struct.pack(">f", 6800.0))
        self.assertAlmostEqual(sess.read_cell(rev.id, 0, 0), 6800.0, places=3)
        sess.write_axis_values(m3d.id, "y", {1: 7200.0})
        self.assertEqual(bytes(sess.working[0x004C:0x0050]), struct.pack(">f", 7200.0))
        self.assertEqual(sess.read_axis_values(m3d.id, "y"), [2000.0, 7200.0])
        sess.write_table_cells(lint.id, {(0, 1): float(0xABCD)})
        self.assertEqual(bytes(sess.working[0x0062:0x0064]), struct.pack("<H", 0xABCD))
        sess.undo()
        sess.undo()
        sess.undo()
        self.assertEqual(bytes(sess.working), bytes(buf))

        # Empty or unrecognized memmodel endian attributes behave as unspecified.
        empty_rom = pack.by_id("EMPTY_ATTR")
        bad_rom = pack.by_id("BAD_ATTR")
        assert empty_rom is not None and bad_rom is not None
        empty_tbl = empty_rom.table_by_name("FloatEmptyAttr")
        bad_tbl = bad_rom.table_by_name("FloatBadAttr")
        assert empty_tbl is not None and bad_tbl is not None
        self.assertEqual(empty_tbl.endian, "big")
        self.assertEqual(bad_tbl.endian, "big")

        # 2) Explicit <memmodel endian="..."> and <romid><endian> (including inheritance and
        #    overrides) must be honored on both read and write.
        explicit_xml = """<?xml version="1.0" encoding="UTF-8"?>
<roms>
  <rom>
    <romid>
      <xmlid>MM_LE_BASE</xmlid>
      <memmodel endian="little">MCU_LE</memmodel>
      <filesize>128</filesize>
    </romid>
    <table name="FloatImplicit" type="1D" storagetype="float">
      <scaling units="bar" expression="x" to_byte="x" format="0.00"/>
    </table>
    <table name="FloatExplicitLE" type="2D" storagetype="float" endian="little" sizey="2">
      <scaling units="RPM" expression="x" to_byte="x" format="0"/>
      <table type="Y Axis" name="Load" storagetype="float" endian="little" sizey="2">
        <scaling units="g/rev" expression="x" to_byte="x" format="0.00"/>
      </table>
    </table>
    <table name="FloatMarkedBE" type="1D" storagetype="float" endian="big">
      <scaling units="V" expression="x" to_byte="x" format="0.00"/>
    </table>
    <table name="Int16Default" type="1D" storagetype="uint16">
      <scaling units="raw" expression="x" to_byte="x" format="0"/>
    </table>
  </rom>
  <rom base="MM_LE_BASE">
    <romid>
      <xmlid>MM_LE_CHILD</xmlid>
      <internalidaddress>0000</internalidaddress>
      <internalidstring>MMLE</internalidstring>
      <memmodel>MCU_LE_REV2</memmodel>
    </romid>
    <table name="FloatImplicit" storageaddress="0x0010"/>
    <table name="FloatExplicitLE" storageaddress="0x0018">
      <table type="Y Axis" storageaddress="0x0020"/>
    </table>
    <table name="FloatMarkedBE" storageaddress="0x0028"/>
    <table name="Int16Default" storageaddress="0x0030"/>
  </rom>
  <rom base="MM_LE_BASE">
    <romid>
      <xmlid>MM_BE_OVERRIDE</xmlid>
      <internalidaddress>0000</internalidaddress>
      <internalidstring>MMBE</internalidstring>
      <memmodel ENDIAN="BIG">SH7058</memmodel>
    </romid>
    <table name="FloatExplicitLE" storageaddress="0x0018">
      <table type="Y Axis" storageaddress="0x0020"/>
    </table>
    <table name="Int16Default" storageaddress="0x0030"/>
  </rom>
  <rom>
    <romid>
      <xmlid>MM_EMPTY_TEXT_LE</xmlid>
      <internalidaddress>0000</internalidaddress>
      <internalidstring>MMET</internalidstring>
      <memmodel endian="little"/>
      <filesize>64</filesize>
    </romid>
    <table name="ScalarFloat" type="1D" storageaddress="0x0010" storagetype="float">
      <scaling units="deg" expression="x" to_byte="x" format="0.0"/>
    </table>
  </rom>
  <rom>
    <romid>
      <xmlid>ROMID_BE_EXPLICIT</xmlid>
      <internalidaddress>0000</internalidaddress>
      <internalidstring>RIBE</internalidstring>
      <memmodel>SH7058</memmodel>
      <endian>big</endian>
      <filesize>64</filesize>
    </romid>
    <table name="LegacyFloat" type="1D" storageaddress="0x0010"
           storagetype="float" endian="little">
      <scaling units="RPM" expression="x" to_byte="x" format="0"/>
    </table>
  </rom>
</roms>
"""
        exp_pack = parse_romraider_xml(explicit_xml)

        # Inherited <memmodel endian="little"> survives child <memmodel> text override.
        le_child = exp_pack.by_id("MM_LE_CHILD")
        assert le_child is not None
        self.assertEqual(le_child.rom_id.memmodel, "MCU_LE_REV2")
        self.assertEqual(le_child.rom_id.endian, "little")
        f_imp = le_child.table_by_name("FloatImplicit")
        f_exp = le_child.table_by_name("FloatExplicitLE")
        f_be = le_child.table_by_name("FloatMarkedBE")
        i_def = le_child.table_by_name("Int16Default")
        assert f_imp is not None and f_exp is not None and f_be is not None and i_def is not None
        assert f_exp.x_axis is not None
        self.assertEqual(f_imp.endian, "little")
        self.assertEqual(f_exp.endian, "little")
        self.assertEqual(f_exp.x_axis.endian, "little")
        self.assertEqual(f_be.endian, "little")
        self.assertEqual(i_def.endian, "little")

        le_buf = bytearray(128)
        le_buf[0:4] = b"MMLE"
        struct.pack_into("<f", le_buf, 0x0010, 1.75)
        struct.pack_into("<2f", le_buf, 0x0018, 6500.0, 6400.0)
        struct.pack_into("<2f", le_buf, 0x0020, 0.8, 1.6)
        struct.pack_into("<f", le_buf, 0x0028, 3.25)
        struct.pack_into("<H", le_buf, 0x0030, 0x2468)
        le_sess = RomSession(le_child, bytes(le_buf))
        self.assertAlmostEqual(le_sess.read_cell(f_imp.id, 0, 0), 1.75, places=4)
        self.assertEqual(le_sess.read_table_matrix(f_exp.id), [[6500.0, 6400.0]])
        self.assertAlmostEqual(float(le_sess.read_axis_values(f_exp.id, "x")[0]), 0.8, places=4)
        self.assertAlmostEqual(float(le_sess.read_axis_values(f_exp.id, "x")[1]), 1.6, places=4)
        self.assertAlmostEqual(le_sess.read_cell(f_be.id, 0, 0), 3.25, places=4)
        self.assertEqual(le_sess.read_cell(i_def.id, 0, 0), float(0x2468))

        le_sess.write_table_cells(f_imp.id, {(0, 0): 2.5})
        self.assertEqual(bytes(le_sess.working[0x0010:0x0014]), struct.pack("<f", 2.5))
        le_sess.write_axis_values(f_exp.id, "x", {0: 1.125})
        self.assertEqual(bytes(le_sess.working[0x0020:0x0024]), struct.pack("<f", 1.125))
        le_sess.write_table_cells(i_def.id, {(0, 0): float(0x1357)})
        self.assertEqual(bytes(le_sess.working[0x0030:0x0032]), struct.pack("<H", 0x1357))

        # Child <memmodel ENDIAN="BIG"> overrides inherited little-endian memmodel.
        be_ov = exp_pack.by_id("MM_BE_OVERRIDE")
        assert be_ov is not None
        self.assertEqual(be_ov.rom_id.endian, "big")
        be_tbl = be_ov.table_by_name("FloatExplicitLE")
        be_int = be_ov.table_by_name("Int16Default")
        assert be_tbl is not None and be_tbl.x_axis is not None and be_int is not None
        self.assertEqual(be_tbl.endian, "big")
        self.assertEqual(be_tbl.x_axis.endian, "big")
        self.assertEqual(be_int.endian, "big")

        # Empty-text <memmodel endian="little"/> still parses explicit little endian.
        mmet = exp_pack.by_id("MM_EMPTY_TEXT_LE")
        assert mmet is not None
        self.assertEqual(mmet.rom_id.endian, "little")
        mmet_tbl = mmet.table_by_name("ScalarFloat")
        assert mmet_tbl is not None
        self.assertEqual(mmet_tbl.endian, "little")
        mmet_buf = bytearray(64)
        mmet_buf[0:4] = b"MMET"
        struct.pack_into("<f", mmet_buf, 0x0010, 18.5)
        mmet_sess = RomSession(mmet, bytes(mmet_buf))
        self.assertAlmostEqual(mmet_sess.read_cell(mmet_tbl.id, 0, 0), 18.5, places=4)
        mmet_sess.write_table_cells(mmet_tbl.id, {(0, 0): 22.25})
        self.assertEqual(bytes(mmet_sess.working[0x0010:0x0014]), struct.pack("<f", 22.25))

        # Explicit <romid><endian>big</endian> honors big-endian even on float endian="little".
        ribe = exp_pack.by_id("ROMID_BE_EXPLICIT")
        assert ribe is not None
        ribe_tbl = ribe.table_by_name("LegacyFloat")
        assert ribe_tbl is not None
        self.assertEqual(ribe_tbl.endian, "big")
        ribe_buf = bytearray(64)
        ribe_buf[0:4] = b"RIBE"
        struct.pack_into(">f", ribe_buf, 0x0010, 7000.0)
        ribe_sess = RomSession(ribe, bytes(ribe_buf))
        self.assertAlmostEqual(ribe_sess.read_cell(ribe_tbl.id, 0, 0), 7000.0, places=3)
        ribe_sess.write_table_cells(ribe_tbl.id, {(0, 0): 7400.0})
        self.assertEqual(bytes(ribe_sess.working[0x0010:0x0014]), struct.pack(">f", 7400.0))


if __name__ == "__main__":
    unittest.main()
