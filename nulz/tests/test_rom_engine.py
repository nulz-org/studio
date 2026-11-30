"""Toolkit-free unit tests for the offline ROM calibration engine (#223)."""

from __future__ import annotations

import ast
import csv
from pathlib import Path
import tempfile
import unittest
import zipfile

from patches import rom_checksums
from tools.can_dashboard.rom import (
    RomDefinitionPack,
    RomSession,
    apply_pclink_math,
    compute_diff_summary,
    compute_view_matrix,
    copy_selection_tsv,
    default_definition_pack_path,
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
    paste_selection_tsv,
    preview_pclink_math,
    smooth_selection,
)


ROOT = Path(__file__).resolve().parents[3]


def _stock_rom_path(rom_label: str) -> Path:
    registry = ROOT / "rom-images/roms.csv"
    with registry.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            if row.get("rom") == rom_label:
                return registry.parent / row["path"]
    raise KeyError(f"ROM {rom_label!r} not found in rom-images/roms.csv")


class RomDefinitionPackTest(unittest.TestCase):
    def test_rom_package_is_toolkit_and_xml_free(self):
        rom_dir = ROOT / "tools/can_dashboard/rom"
        forbidden = {"PySide6", "tkinter", "xml"}
        for path in sorted(rom_dir.glob("*.py")):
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
        pack_path = default_definition_pack_path()
        self.assertIsNotNone(pack_path)
        assert pack_path is not None

        pack = load_definition_pack(pack_path)
        self.assertEqual(pack.schema_version, 1)
        self.assertIn("JK08A", pack.rom_ids())
        self.assertIn("1ND0A", pack.rom_ids())
        self.assertIn("JL20A", pack.rom_ids())

        dir_pack = load_definition_pack(pack_path.parent)
        self.assertEqual(dir_pack.rom_ids(), pack.rom_ids())

        with tempfile.TemporaryDirectory() as tmp:
            zip_path = Path(tmp) / "vq-defs-test.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("defs/vq-rom-defs.json", pack_path.read_bytes())
            zip_pack = load_definition_pack(zip_path)
            self.assertEqual(zip_pack.rom_ids(), pack.rom_ids())

    def test_jk08a_definition_carries_all_table_types_and_channel_bindings(self):
        pack = load_definition_pack(default_definition_pack_path())
        jk08a = pack.by_id("JK08A")
        self.assertIsNotNone(jk08a)
        assert jk08a is not None

        types = {tbl.type for tbl in jk08a.tables}
        self.assertTrue({"3D", "2D", "1D", "Switch", "BitwiseSwitch"} <= types)
        self.assertIsNotNone(jk08a.checksum_layout)
        self.assertEqual(jk08a.checksum_layout.key, "sh7058_7mfkavn86")

        # Verify logparam -> canonical channel_key resolution on a 3D map.
        cvtc = jk08a.table_by_name("Map 1 - Exhaust CVTC Target - Main")
        self.assertIsNotNone(cvtc)
        assert cvtc is not None
        self.assertEqual(cvtc.type, "3D")
        self.assertEqual(cvtc.rows, 16)
        self.assertEqual(cvtc.cols, 16)
        self.assertIsNotNone(cvtc.x_axis)
        self.assertIsNotNone(cvtc.y_axis)
        self.assertEqual(cvtc.x_axis.channel_key, "normalized_load")
        self.assertEqual(cvtc.y_axis.channel_key, "stock_rpm")

    def test_scaling_expression_rejects_unsafe_ast(self):
        self.assertAlmostEqual(eval_scaling_expr("(x-128)*0.5", 140), 6.0)
        self.assertAlmostEqual(eval_scaling_expr("110-x", 90), 20.0)
        with self.assertRaises(ValueError):
            eval_scaling_expr("__import__('os').system('echo hi')", 1.0)


class RomSessionAndChecksumsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pack: RomDefinitionPack = load_definition_pack(
            default_definition_pack_path()
        )
        cls.jk08a_stock = _stock_rom_path("JK08A")

    def test_autodetect_edit_preserve_bytes_and_recalculate_real_checksums(self):
        session = RomSession.open_image(self.jk08a_stock, self.pack)
        self.assertEqual(session.definition.rom_id.xmlid, "JK08A")
        self.assertEqual(session.warnings, [])
        initial_report = session.verify_checksums()
        self.assertIsNotNone(initial_report)
        assert initial_report is not None
        self.assertTrue(initial_report.valid)

        cvtc = session.definition.table_by_name("Map 1 - Exhaust CVTC Target - Main")
        assert cvtc is not None
        orig_val = session.read_cell(cvtc.id, 3, 4)
        changed = session.write_table_cells(cvtc.id, {(3, 4): orig_val + 2.5})
        self.assertTrue(changed)
        self.assertAlmostEqual(session.read_cell(cvtc.id, 3, 4), orig_val + 2.5)
        self.assertEqual(session.modified_cells(cvtc.id), {(3, 4)})

        # Exported bytes must pass patches.rom_checksums.require_valid AND keep untouched bytes identical.
        exported = session.export_bytes(recalculate_checksums=True)
        layout = rom_checksums.layout_for_rom("JK08A")
        verified = rom_checksums.require_valid(exported, layout)
        self.assertTrue(verified.valid)

        cs_offsets = rom_checksums.checksum_byte_offsets(layout)
        edited_offset = cvtc.address + (3 * cvtc.cols + 4) * cvtc.element_width
        allowed_diff = set(cs_offsets) | {edited_offset}
        actual_diff = {
            idx
            for idx, (a, b) in enumerate(zip(session.stock_bytes, exported))
            if a != b
        }
        self.assertTrue(actual_diff <= allowed_diff)
        self.assertIn(edited_offset, actual_diff)

        # Atomic file export round-trip.
        with tempfile.TemporaryDirectory() as tmp:
            out_path = session.export_file(Path(tmp) / "jk08a-mod.bin")
            self.assertEqual(out_path.read_bytes(), exported)

    def test_cross_check_checksums_on_sh7058_and_sh7059_stocks(self):
        for rom_name in ("JK08A", "JK00D", "1ND0A"):
            with self.subTest(rom=rom_name):
                stock_path = _stock_rom_path(rom_name)
                session = RomSession.open_image(stock_path, self.pack)
                self.assertEqual(session.definition.rom_id.xmlid, rom_name)
                report = session.verify_checksums()
                self.assertIsNotNone(report)
                assert report is not None
                self.assertTrue(report.valid)
                # Mutate first 3D table cell and verify exported checksums match patches/rom_checksums.py.
                tbl3d = next(t for t in session.definition.tables if t.is_3d)
                before = session.read_cell(tbl3d.id, 0, 0)
                session.write_table_cells(tbl3d.id, {(0, 0): before + 1.0})
                exported = session.export_bytes(recalculate_checksums=True)
                rom_checksums.require_valid(
                    exported, rom_checksums.layout_for_rom(rom_name)
                )

    def test_bit_mask_preserves_unmasked_high_bit(self):
        session = RomSession.open_image(self.jk08a_stock, self.pack)
        masked_tbl = next(
            (t for t in session.definition.tables if t.bit_mask is not None and t.is_3d),
            None,
        )
        self.assertIsNotNone(masked_tbl)
        assert masked_tbl is not None
        off = masked_tbl.address
        # Force bit 7 ON in working buffer, then edit masked bits only.
        session.working[off] = 0x80 | (session.working[off] & 0x7F)
        before_high = session.working[off] & ~masked_tbl.bit_mask
        session.write_table_cells(masked_tbl.id, {(0, 0): 15.0})
        self.assertEqual(session.working[off] & ~masked_tbl.bit_mask, before_high)

    def test_switch_and_bitwise_switch_editing_and_undo(self):
        session = RomSession.open_image(self.jk08a_stock, self.pack)
        sw = session.definition.table_by_name("Developer Immobilizer")
        assert sw is not None
        orig_state, _ = session.read_switch_state(sw.id)
        self.assertEqual(orig_state, "Enabled (Stock)")
        session.write_switch_state(sw.id, "Disabled (IMMO OFF)")
        self.assertEqual(session.read_switch_state(sw.id)[0], "Disabled (IMMO OFF)")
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
        wrong_def = self.pack.by_id("1ND0A")
        assert wrong_def is not None
        session = RomSession.open_image(
            self.jk08a_stock, self.pack, definition=wrong_def
        )
        self.assertTrue(session.warnings)
        self.assertIn("ROM ID mismatch", session.warnings[0])

    def test_undo_redo_short_term_and_reverts(self):
        session = RomSession.open_image(self.jk08a_stock, self.pack)
        tbl = session.definition.table_by_name("Map 1 - Exhaust CVTC Target - Main")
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
        cls.pack = load_definition_pack(default_definition_pack_path())
        cls.jk08a_stock = _stock_rom_path("JK08A")

    def _session_and_3d(self):
        session = RomSession.open_image(self.jk08a_stock, self.pack)
        tbl = session.definition.table_by_name("Map 1 - Exhaust CVTC Target - Main")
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
        session.load_compare(self.jk08a_stock)
        delta_mat = compute_view_matrix(session, tbl.id, "delta")
        stock_00 = session.read_cell(tbl.id, 0, 0, source="stock")
        self.assertAlmostEqual(delta_mat[0][0], 5.0 - stock_00)

        pct_mat = compute_view_matrix(session, tbl.id, "pct_diff")
        self.assertEqual(len(pct_mat), tbl.rows)

        summary = compute_diff_summary(session, against="stock")
        self.assertTrue(any(item.table_id == tbl.id and item.changed_cells > 0 for item in summary))


if __name__ == "__main__":
    unittest.main()
