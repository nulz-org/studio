"""Unit tests for ROM definition manager discovery, loading, and overlays."""

from __future__ import annotations

import json
import math
import struct
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any, cast

from nulz import settings as dashboard_settings
from nulz.rom import (
    AxisDef,
    BitDef,
    DefinitionManager,
    DefinitionSourceEntry,
    RomDefinition,
    RomIdDef,
    RomRaiderXmlProvider,
    RomSession,
    ScalingDef,
    TableDef,
    eval_scaling_expr,
    parse_romraider_xml,
)
from tests._rom_engine_helpers import (
    _build_synthetic_fixture,
)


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
            _pack, statuses = mgr.load_all()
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
                    dashboard_settings.DefinitionSourceSetting(path=e.path, enabled=e.enabled)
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
            lscale = lpack.roms[0].tables[0].scaling
            assert lscale is not None
            self.assertEqual(lscale.units, "\xb0C")

            # ZIP bomb guard rejects entries exceeding MAX_DEF_FILE_BYTES.
            zp = tmp_dir / "bomb.zip"
            with zipfile.ZipFile(zp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(
                    "huge.xml", b"<roms>" + b" " * (rom_defs.MAX_DEF_FILE_BYTES + 128) + b"</roms>"
                )
            with self.assertRaisesRegex(ValueError, "exceeds.*limit"):
                prov.load(zp)

            # Deep reverse-ordered inheritance chain raises ValueError (not RecursionError).
            n_chain = MAX_INHERITANCE_DEPTH + 10
            parts = [
                "<roms>",
                *(
                    f'<rom base="R{i - 1}"><romid><xmlid>R{i}</xmlid></romid></rom>'
                    for i in range(n_chain, 0, -1)
                ),
                (
                    "<rom><romid><xmlid>R0</xmlid><internalidaddress>0</internalidaddress>"
                    "<internalidstring>R0</internalidstring></romid></rom></roms>"
                ),
            ]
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
                '<roms><scalingbase name="DegC" units="degC" expression="x-40" '
                'to_byte="x+40" format="0.0"/>'
                '<scalingbase name="SharedS" units="OLD" expression="x" '
                'to_byte="x" format="0"/></roms>',
                encoding="utf-8",
            )
            base_xml = tmp_dir / "base.xml"
            base_xml.write_text(
                """<roms>
                  <scalingbase name="SharedS" units="PARENT_FILE"
                               expression="x*2" to_byte="x/2" format="0.0"/>
                  <rom>
                    <romid><xmlid>B1</xmlid><filesize>512k</filesize></romid>
                    <table name="Temp" type="1D" storagetype="uint8"
                           category="Fuel///Temp" userlevel="high">
                      <scaling base="DegC"/>
                      <scaling units="degF" expression="x*1.8-40"
                               to_byte="(x+40)/1.8" format="0.0"/>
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
                    <table name="Map2D" type="2D" storagetype="uint8"
                           sizex="3" flipx="true" flipy="true">
                      <table type="Static X Axis" sizex="3">
                        <data>10</data><data>20</data><data>30</data>
                      </table>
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
                  <scalingbase name="SharedS" units="CHILD_FILE"
                               expression="x*3" to_byte="x/3" format="0.0"/>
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

            # Offset 0x10000 applied to internalidaddress and table addresses,
            # matching internalidhex.
            img = bytearray(64)
            img[0:4] = bytes.fromhex("DEADBEEF")
            img[0x10] = 100
            img[0x12] = 20
            img[0x14:0x16] = b"\x01\x23"
            img[0x20:0x23] = bytes([1, 2, 3])
            self.assertTrue(c1.match_image(img))
            self.assertEqual(c1.rom_id.offset, 0x10000)

            temp = c1.table_by_name("Temp")
            assert temp is not None and temp.scaling is not None
            self.assertEqual(temp.address, 0x10)
            self.assertEqual(temp.category, "Fuel / Temp")
            self.assertEqual(temp.userlevel, 1)
            # Partial scaling override preserved expression/to_byte AND sibling degF scaling!
            self.assertEqual(temp.scaling.units, "degC")
            self.assertEqual(temp.scaling.expression, "x-40")
            self.assertEqual(temp.scaling.format, "0.00")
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

            # 2D flipx+flipy did NOT cancel via XOR, and Static X Axis was NOT reversed.
            m2d = c1.table_by_name("Map2D")
            assert m2d is not None
            self.assertTrue(m2d.flip_x)
            self.assertEqual(sess.read_table_matrix(m2d.id), [[3.0, 2.0, 1.0]])
            self.assertEqual(sess.read_axis_values(m2d.id, "x"), [10.0, 20.0, 30.0])

            # Wildcard file_size == 0 must not steal exact file_size match;
            # non-latin-1 ID must not crash.
            wild_pack = parse_romraider_xml(
                """<roms>
                  <rom><romid><xmlid>BAD_UTF</xmlid><internalidaddress>0</internalidaddress>
                  <internalidstring>Ω</internalidstring></romid></rom>
                  <rom><romid><xmlid>WILD</xmlid><internalidaddress>0</internalidaddress>
                  <internalidstring>ABCD</internalidstring></romid></rom>
                  <rom><romid><xmlid>EXACT</xmlid><internalidaddress>0</internalidaddress>
                  <internalidstring>ABCD</internalidstring><filesize>64</filesize></romid></rom>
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
                    """<roms><rom><romid><xmlid>BWBAD</xmlid><internalidaddress>0</internalidaddress>
                    <internalidstring>B</internalidstring></romid>
                    <table name="BW" type="BitwiseSwitch" storageaddress="0x10" storagetype="uint8">
                      <bit name="TooHigh" position="8"/>
                    </table></rom></roms>"""
                )

    def test_signed_bitwise_bitmask_revert_undo_mirrors_and_nan_ops(self) -> None:
        from nulz.rom import ops
        from nulz.rom.defs import BitDef, RomDefinition, RomIdDef, SwitchStateDef, TableDef
        from nulz.rom.tracker import interpolate_map_output

        # Signed int8 BitwiseSwitch MSB + shared bit_mask (0x7F / 0x80) with mirror +
        # 4B bloblist Switch + NaN float 2D.
        t_bw = TableDef(
            id="bw_i8",
            type="BitwiseSwitch",
            name="BW i8",
            category="G",
            description="",
            address=0x10,
            storage_type="int8",
            endian="big",
            size_x=1,
            size_y=1,
            bits=(BitDef("LSB", 0), BitDef("MSB", 7)),
        )
        t_lo = TableDef(
            id="m_lo",
            type="1D",
            name="Mask Lo",
            category="G",
            description="",
            address=0x20,
            storage_type="int8",
            endian="big",
            size_x=1,
            size_y=1,
            bit_mask=0x7F,
            scaling=ScalingDef(),
            mirrors=(0x30,),
        )
        t_hi = TableDef(
            id="m_hi",
            type="1D",
            name="Mask Hi",
            category="G",
            description="",
            address=0x20,
            storage_type="int8",
            endian="big",
            size_x=1,
            size_y=1,
            bit_mask=0x80,
            scaling=ScalingDef(),
            mirrors=(0x30,),
        )
        t_sw = TableDef(
            id="sw_blob",
            type="Switch",
            name="BlobSw",
            category="G",
            description="",
            address=0x40,
            storage_type="bloblist",
            endian="big",
            size_x=4,
            size_y=1,
            states=(
                SwitchStateDef("A", b"\x01\x02\x03\x04"),
                SwitchStateDef("B", b"\xaa\xbb\xcc\xdd"),
            ),
        )
        t_fl = TableDef(
            id="fl_2d",
            type="2D",
            name="Float2D",
            category="G",
            description="",
            address=0x50,
            storage_type="float",
            endian="big",
            size_x=4,
            size_y=1,
            scaling=ScalingDef(units="raw", expression="x*2", to_raw="x/2", format="0.00"),
        )
        rdef = RomDefinition(
            rom_id=RomIdDef(
                xmlid="HARD", internal_id_address=0, internal_id_string="HARD", file_size=128
            ),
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
            sess.active_axis_scaling("fl_2d", cast("Any", "z"))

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

        # 2. ScalingDef formatting: %f default 6 decimals, 0.0%, suffix dots, %04.4X,
        # OOM clamp, and coarse_step overflow.
        self.assertEqual(ScalingDef(format="%f").format_value(14.7), "14.700000")
        self.assertEqual(ScalingDef(format="0.0%").format_value(0.123), "12.3%")
        self.assertEqual(ScalingDef(format="0.00 deg.").format_value(12.345), "12.35")
        self.assertEqual(ScalingDef(format="0.00;-0.000").decimals(), 2)
        self.assertEqual(ScalingDef(format="%04.4X").format_value(0x2A), "0x002A")
        self.assertLessEqual(ScalingDef(format="%.999999999f").decimals(), 15)
        self.assertLessEqual(len(ScalingDef(format="%999999999X").format_value(1.0)), 40)
        self.assertTrue(math.isfinite(ScalingDef(fine=1e308).coarse_step()))

        # 3. RomRaider XML: scaling overrides, chained scalingbase, BitwiseSwitch sizey=4 &
        # bit merge by position, duplicate child tables, 2D X/Y axis mismatch, static axis
        # size override, case-insensitive match, orphan stub filtering, empty attrs,
        # internalidhex with 0x tokens, and multi-ROM bad-base isolation.
        xml = """<roms>
          <scalingbase name="BaseA" units="deg" expression="x*0.5" to_byte="x*2" format="0.0"/>
          <scalingbase name="BaseB" base="BaseA" format="0.00"/>
          <scalingbase name="RPM50" units="RPM" expression="x*50" to_byte="x/50" format="0"/>
          <rom>
            <romid><xmlid>BASE</xmlid><offset>0x10</offset></romid>
            <table name="MAF" type="2D" category="Fuel"
                   storagetype="uint16" endian="little" sizex="2">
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
              <table type="Static X Axis" sizex="4">
                <data>1</data><data>2</data><data>3</data><data>4</data>
              </table>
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
            <romid><xmlid>BROKEN_CHILD</xmlid><internalidaddress>0</internalidaddress>
            <internalidstring>BRK</internalidstring></romid>
          </rom>
        </roms>"""
        pack = parse_romraider_xml(xml)
        self.assertEqual(pack.rom_ids(), ("CHILD1",))
        rom = pack.roms[0]
        img = bytearray(0x80)
        img[0x10:0x12] = b"\x31\x4a"
        self.assertTrue(rom.match_image(img))
        mafs = [t for t in rom.tables if t.name.lower() == "maf"]
        self.assertEqual(len(mafs), 2)
        self.assertEqual(mafs[0].category, "Fuel")
        self.assertEqual(mafs[0].endian, "little")
        assert mafs[0].scaling is not None and mafs[0].x_axis is not None
        self.assertEqual(mafs[0].scaling.units, "Airflow g/s")
        self.assertAlmostEqual(mafs[0].scaling.eng_to_raw(2.0), 8.0)
        self.assertEqual(mafs[0].x_axis.address, 0x28)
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

        # 4. Cross-file same-xmlid overlay + local scalingbase precedence + parse error
        # propagation in DefinitionManager.
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            base_f = td / "base.xml"
            base_f.write_text(
                '<roms><scalingbase name="S1" units="u" expression="x*2" to_byte="x/2"/>'
                "<rom><romid><xmlid>OV1</xmlid><internalidaddress>0</internalidaddress>"
                "<internalidstring>OV1</internalidstring></romid>"
                '<table name="T1" type="1D" storageaddress="0x10" storagetype="uint8">'
                '<scaling base="S1"/></table>'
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
                "<roms><rom><romid><xmlid>LOW1</xmlid><internalidaddress>0</internalidaddress>"
                "<internalidstring>LOW1</internalidstring></romid>"
                '<table name="T" type="1D" storageaddress="0x10" storagetype="uint8">'
                '<scaling base="S1"/></table>'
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
            ov1 = mpack.by_id("OV1")
            assert ov1 is not None
            self.assertEqual(ov1.tables[0].address, 0x12)
            low1 = mpack.by_id("LOW1")
            assert low1 is not None and low1.tables[0].scaling is not None
            self.assertAlmostEqual(
                low1.tables[0].scaling.raw_to_eng(1.0),
                3.0,
            )
            self.assertFalse(mstatuses[3].loaded)

        # 5. BitwiseSwitch shared-byte preservation, overlapping bit_mask resync,
        # _merge_byte_edits pop, interpolate_axis negative index guard,
        # apply_pclink_math NaN skip, and compute_diff_summary short compare.
        bw_a = TableDef(
            id="bw_a",
            type="BitwiseSwitch",
            name="A",
            category="Cfg",
            description="",
            address=0x00,
            storage_type="uint8",
            endian="big",
            size_x=1,
            size_y=1,
            bits=(BitDef(name="b0", position=0),),
        )
        bw_b = TableDef(
            id="bw_b",
            type="BitwiseSwitch",
            name="B",
            category="Cfg",
            description="",
            address=0x00,
            storage_type="uint8",
            endian="big",
            size_x=1,
            size_y=1,
            bits=(BitDef(name="b7", position=7),),
        )
        m1 = TableDef(
            id="m1",
            type="1D",
            name="M1",
            category="Cfg",
            description="",
            address=0x04,
            storage_type="uint16",
            endian="big",
            size_x=1,
            size_y=1,
            bit_mask=0x0003,
            scaling=ScalingDef(),
            mirrors=(0x10,),
        )
        m2 = TableDef(
            id="m2",
            type="1D",
            name="M2",
            category="Cfg",
            description="",
            address=0x05,
            storage_type="uint8",
            endian="big",
            size_x=1,
            size_y=1,
            bit_mask=0xF0,
            scaling=ScalingDef(),
            mirrors=(0x11,),
        )
        m3 = TableDef(
            id="m3",
            type="1D",
            name="M3",
            category="Cfg",
            description="",
            address=0x04,
            storage_type="uint16",
            endian="big",
            size_x=1,
            size_y=1,
            bit_mask=0x000C,
            scaling=ScalingDef(),
            mirrors=(0x10,),
        )
        flt_tbl = TableDef(
            id="flt",
            type="2D",
            name="Flt",
            category="Test",
            description="",
            address=0x20,
            storage_type="float",
            endian="big",
            size_x=3,
            size_y=1,
            scaling=ScalingDef(),
            x_axis=AxisDef(
                kind="rom",
                name="X",
                address=0x30,
                storage_type="uint8",
                endian="big",
                length=4,
                scaling=ScalingDef(),
                static_values=None,
            ),
        )
        mirror_only_short = TableDef(
            id="mshort",
            type="2D",
            name="MShort",
            category="Test",
            description="",
            address=0x38,
            storage_type="uint8",
            endian="big",
            size_x=2,
            size_y=1,
            scaling=ScalingDef(),
            mirrors=(0x08,),
        )
        srom = RomDefinition(
            rom_id=RomIdDef(
                xmlid="S1", internal_id_address=0, internal_id_string="", file_size=0x40
            ),
            checksum_layout=None,
            tables=(bw_a, bw_b, m1, m2, m3, flt_tbl, mirror_only_short),
        )
        sbuf = bytearray(0x40)
        sbuf[0x04:0x06] = b"\x00\xad"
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
        self.assertEqual(sess.working[0x10:0x12], b"\x00\xad")
        self.assertEqual(sess.check_mirror_parity(), [])
        self.assertEqual(
            rom_engine._merge_byte_edits(bytearray(b"\x11\x11"), {0: b"\x22\x22", 1: b"\x11"})[
                0
            ].after,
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
        import random
        import zipfile
        from hashlib import sha256

        from nulz.rom import checksums as rom_cs
        from nulz.rom import defs as rom_defs
        from nulz.rom import ops
        from nulz.rom.def_manager import DefinitionManager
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
            id="t_pct",
            type="2D",
            name="Duty",
            category="Boost",
            description="",
            address=0x10,
            storage_type="uint8",
            endian="big",
            size_x=2,
            size_y=1,
            scaling=sc_duty,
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
                "<rom><romid><xmlid>GOOD</xmlid><internalidaddress>0</internalidaddress>"
                "<internalidstring>G</internalidstring></romid></rom>"
                "<rom base='CB'><romid><xmlid>CA</xmlid><internalidaddress>0</internalidaddress>"
                "<internalidstring>A</internalidstring></romid></rom>"
                "<rom base='CA'><romid><xmlid>CB</xmlid><internalidaddress>0</internalidaddress>"
                "<internalidstring>B</internalidstring></romid></rom>"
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
                "<roms><rom><romid><xmlid>OVX</xmlid><internalidaddress>0</internalidaddress>"
                "<internalidstring>OVX</internalidstring></romid>"
                "<table name='Base' type='1D' storageaddress='0x10' storagetype='uint8'/>"
                "</rom></roms>",
                encoding="utf-8",
            )
            ov_pack = RomRaiderXmlProvider().load(ov_dir)
            ov_rom = ov_pack.by_id("OVX")
            self.assertIsNotNone(ov_rom)
            assert ov_rom is not None
            self.assertEqual({t.name for t in ov_rom.tables}, {"Base", "Extra"})

            # DefinitionManager.from_settings_list ignores non-string path=None.
            mgr_none = DefinitionManager.from_settings_list([{"path": None}, {"path": str(ov_dir)}])
            self.assertEqual(len(mgr_none.entries()), 1)

        # 6. XML inheritance: 2D cross-slot/sizey, 3-level stub clear, placeholder replace,
        # and internalidaddress offset.
        inh_xml = """<roms>
          <scalingbase name="RawU8" units="raw" expression="x" to_byte="x"
                       storagetype="uint8" format="0" fineincrement="1" coarseincrement="10"/>
          <rom>
            <romid><xmlid>BASE</xmlid><offset>0x10000</offset>
            <internalidaddress>0x12000</internalidaddress></romid>
            <table name="Static2D" type="2D" storagetype="uint8" sizex="4">
              <table type="Static X Axis" sizex="4">
                <data>1</data><data>2</data><data>3</data><data>4</data>
              </table>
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
            <table name="Static2D" storageaddress="0x100">
              <table type="Static Y Axis" sizey="2"/>
            </table>
            <table name="Rom2D" storageaddress="0x200" sizey="8">
              <table storageaddress="0x300"/>
            </table>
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
        static_2d = mid.table_by_name("Static2D")
        rom_2d = mid.table_by_name("Rom2D")
        assert static_2d is not None and rom_2d is not None
        self.assertEqual(static_2d.size_x, 2)
        self.assertEqual(rom_2d.size_x, 8)
        ph_tbl = mid.table_by_name("PlaceholderTbl")
        assert ph_tbl is not None and ph_tbl.scaling is not None
        self.assertEqual(ph_tbl.scaling.format, "0.000")
        self.assertIsNone(ph_tbl.scaling.fine)
        self.assertIsNotNone(mid.table_by_name("LaterDefined"))

        # 7. Checksum validation: retained_sum16 outside prefix, unaligned exclusions,
        # bad recalculation_order.
        cs_img = bytearray(0x20)
        cs_img[0x10:0x14] = b"\x12\x34\x56\x78"
        bad_retained = rom_defs.ChecksumLayoutDef(
            key="bad_ret",
            rom_size=0x20,
            recalculation_order=("s1", "s2"),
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
            key="bad_ex",
            rom_size=0x20,
            recalculation_order=("rt",),
            sum16_domains=(),
            runtime32_domains=(
                rom_defs.Runtime32DomainDef(
                    "rt",
                    xor_field=0x00,
                    sum_field=0x04,
                    start=0x00,
                    end=0x10,
                    exclusions=frozenset({0x02}),
                ),
            ),
            build_stock_prefix=None,
        )
        with self.assertRaises(rom_cs.ChecksumError):
            rom_cs.verify_checksums(cs_img, bad_excl)

        # 8. resync_mirrors does not poison _short_term, and empty BitwiseSwitch never
        # clobbers neighbor.
        t_mir = TableDef(
            id="tm",
            type="1D",
            name="Mir",
            category="G",
            description="",
            address=0x10,
            storage_type="uint8",
            endian="big",
            size_x=1,
            size_y=1,
            scaling=ScalingDef(),
            mirrors=(0x14,),
        )
        bw_empty = TableDef(
            id="bw_empty",
            type="BitwiseSwitch",
            name="Empty",
            category="G",
            description="",
            address=0x18,
            storage_type="uint8",
            endian="big",
            size_x=1,
            size_y=1,
            bits=(),
        )
        bw_real = TableDef(
            id="bw_real",
            type="BitwiseSwitch",
            name="Real",
            category="G",
            description="",
            address=0x18,
            storage_type="uint8",
            endian="big",
            size_x=1,
            size_y=1,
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
        rng = random.Random(1337)  # noqa: S311
        fz_buf = bytearray(0x20)
        fz_buf[0x10] = 10
        fz_buf[0x14] = 10
        fz_buf[0x18] = 0b0101_0000
        fzsess = RomSession(
            RomDefinition(RomIdDef("FZ", 0, "", file_size=0x20), None, (t_mir, bw_empty, bw_real)),
            bytes(fz_buf),
        )
        for _ in range(200):
            act = rng.choice(
                ["w_tm", "w_bw", "undo", "redo", "st", "rev_tm", "rev_empty", "resync"]
            )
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
                sum(1 for a, b in zip(fzsess.stock_bytes, fzsess.working, strict=True) if a != b),
            )

    def test_romraider_endian_precedence_and_integer_table_overrides(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
<roms>
  <rom>
    <romid>
      <xmlid>ROMID_BE_INT_LE</xmlid><internalidaddress>0000</internalidaddress>
      <internalidstring>RBLE</internalidstring><endian>big</endian><filesize>128</filesize>
    </romid>
    <table name="IntLEWithAxes" type="3D" storageaddress="0x0010"
           storagetype="uint16" endian="little" sizex="2" sizey="1">
      <scaling units="raw" expression="x" to_byte="x" format="0"/>
      <table type="X Axis" name="InheritedLE" storageaddress="0x0018"
             storagetype="uint16" sizex="2"/>
      <table type="Y Axis" name="ExplicitBE" storageaddress="0x0020"
             storagetype="uint16" endian="big" sizey="1"/>
    </table>
    <table name="LegacyFloat" type="1D" storageaddress="0x0028"
           storagetype="float" endian="little"/>
  </rom>
  <rom>
    <romid>
      <xmlid>ROMID_LE_INT_BE</xmlid><internalidaddress>0000</internalidaddress>
      <internalidstring>RLBE</internalidstring><endian>little</endian><filesize>128</filesize>
    </romid>
    <table name="IntExplicitBE" type="1D" storageaddress="0x0010"
           storagetype="uint16" endian="big"/>
    <table name="IntDefaultLE" type="1D" storageaddress="0x0014" storagetype="uint16"/>
    <table name="FloatLE" type="1D" storageaddress="0x0018" storagetype="float"/>
  </rom>
  <rom>
    <romid>
      <xmlid>SAME_ROM_MM_WINS_LE</xmlid><internalidaddress>0000</internalidaddress>
      <internalidstring>SMLE</internalidstring><endian>big</endian>
      <memmodel endian="little">MCU_LE</memmodel><filesize>128</filesize>
    </romid>
    <table name="IntMarkedBE" type="1D" storageaddress="0x0010"
           storagetype="uint16" endian="big"/>
    <table name="FloatMarkedBE" type="1D" storageaddress="0x0014"
           storagetype="float" endian="big"/>
  </rom>
  <rom>
    <romid>
      <xmlid>SAME_ROM_MM_WINS_BE</xmlid><internalidaddress>0000</internalidaddress>
      <internalidstring>SMBE</internalidstring><endian>little</endian>
      <memmodel endian="big">SH7058</memmodel><filesize>128</filesize>
    </romid>
    <table name="IntMarkedLE" type="1D" storageaddress="0x0010"
           storagetype="uint16" endian="little"/>
    <table name="FloatMarkedLE" type="1D" storageaddress="0x0014"
           storagetype="float" endian="little"/>
  </rom>
  <rom>
    <romid>
      <xmlid>BASE_MM_LE</xmlid><memmodel endian="little">MCU_BASE</memmodel><filesize>128</filesize>
    </romid>
    <table name="BaseInt" type="1D" storagetype="uint16" endian="big"/>
    <table name="BaseFloat" type="1D" storagetype="float" endian="big"/>
  </rom>
  <rom base="BASE_MM_LE">
    <romid>
      <xmlid>CHILD_ROMID_BE_UNDER_MM_LE</xmlid><internalidaddress>0000</internalidaddress>
      <internalidstring>CML1</internalidstring><endian>big</endian><memmodel>MCU_CHILD</memmodel>
    </romid>
    <table name="BaseInt" storageaddress="0x0010"/>
    <table name="BaseFloat" storageaddress="0x0014"/>
  </rom>
  <rom>
    <romid><xmlid>BASE_ROMID_BE</xmlid><endian>big</endian><filesize>128</filesize></romid>
    <table name="BaseInt" type="1D" storagetype="uint16" endian="big"/>
    <table name="BaseFloat" type="1D" storagetype="float" endian="big"/>
  </rom>
  <rom base="BASE_ROMID_BE">
    <romid>
      <xmlid>CHILD_MM_LE_UNDER_ROMID_BE</xmlid><internalidaddress>0000</internalidaddress>
      <internalidstring>CML2</internalidstring><memmodel endian="little">MCU_LE_CHILD</memmodel>
    </romid>
    <table name="BaseInt" storageaddress="0x0010"/>
    <table name="BaseFloat" storageaddress="0x0014"/>
  </rom>
  <rom>
    <romid>
      <xmlid>OVERLAY_MM</xmlid><internalidaddress>0000</internalidaddress>
      <internalidstring>OVMM</internalidstring>
      <memmodel endian="big">MCU_OV</memmodel><filesize>64</filesize>
    </romid>
    <table name="OvInt" type="1D" storageaddress="0x0010" storagetype="uint16" endian="big"/>
  </rom>
  <rom base="OVERLAY_MM">
    <romid><xmlid>OVERLAY_MM</xmlid><memmodel endian="little">MCU_OV_LE</memmodel></romid>
    <table name="OvFloat" type="1D" storageaddress="0x0014" storagetype="float" endian="big"/>
  </rom>
</roms>
"""
        pack = parse_romraider_xml(xml)

        # 1) <romid><endian>big</endian> preserves per-table/per-axis integer endian="little"
        #    while keeping float endian="little" big-endian.
        rble = pack.by_id("ROMID_BE_INT_LE")
        assert rble is not None
        self.assertEqual(rble.rom_id.endian, "big")
        int_le = rble.table_by_name("IntLEWithAxes")
        leg_fl = rble.table_by_name("LegacyFloat")
        assert int_le is not None and leg_fl is not None
        assert int_le.x_axis is not None and int_le.y_axis is not None
        self.assertEqual(
            (int_le.endian, int_le.x_axis.endian, int_le.y_axis.endian, leg_fl.endian),
            ("little", "little", "big", "big"),
        )
        buf1 = bytearray(128)
        buf1[0:4] = b"RBLE"
        struct.pack_into("<2H", buf1, 0x0010, 0x1234, 0x5678)
        struct.pack_into("<2H", buf1, 0x0018, 0x0102, 0x0304)
        struct.pack_into(">H", buf1, 0x0020, 0x0506)
        struct.pack_into(">f", buf1, 0x0028, 6500.0)
        s1 = RomSession(rble, bytes(buf1))
        self.assertEqual(s1.read_table_matrix(int_le.id), [[float(0x1234), float(0x5678)]])
        self.assertEqual(s1.read_axis_values(int_le.id, "x"), [float(0x0102), float(0x0304)])
        self.assertEqual(s1.read_axis_values(int_le.id, "y"), [float(0x0506)])
        self.assertAlmostEqual(s1.read_cell(leg_fl.id, 0, 0), 6500.0, places=3)
        s1.write_table_cells(int_le.id, {(0, 0): float(0xABCD)})
        self.assertEqual(bytes(s1.working[0x0010:0x0012]), struct.pack("<H", 0xABCD))
        s1.write_axis_values(int_le.id, "y", {0: float(0x2244)})
        self.assertEqual(bytes(s1.working[0x0020:0x0022]), struct.pack(">H", 0x2244))
        s1.write_table_cells(leg_fl.id, {(0, 0): 7100.0})
        self.assertEqual(bytes(s1.working[0x0028:0x002C]), struct.pack(">f", 7100.0))

        # 2) Reverse: <romid><endian>little</endian> preserves per-table uint16 endian="big"
        #    while defaulting untagged uint16 and float tables to little-endian.
        rlbe = pack.by_id("ROMID_LE_INT_BE")
        assert rlbe is not None
        self.assertEqual(rlbe.rom_id.endian, "little")
        int_be = rlbe.table_by_name("IntExplicitBE")
        int_def = rlbe.table_by_name("IntDefaultLE")
        fl_le = rlbe.table_by_name("FloatLE")
        assert int_be is not None and int_def is not None and fl_le is not None
        self.assertEqual((int_be.endian, int_def.endian, fl_le.endian), ("big", "little", "little"))
        buf2 = bytearray(128)
        buf2[0:4] = b"RLBE"
        struct.pack_into(">H", buf2, 0x0010, 0x1357)
        struct.pack_into("<H", buf2, 0x0014, 0x2468)
        struct.pack_into("<f", buf2, 0x0018, 2.75)
        s2 = RomSession(rlbe, bytes(buf2))
        self.assertEqual(s2.read_cell(int_be.id, 0, 0), float(0x1357))
        self.assertEqual(s2.read_cell(int_def.id, 0, 0), float(0x2468))
        self.assertAlmostEqual(s2.read_cell(fl_le.id, 0, 0), 2.75, places=4)
        s2.write_table_cells(int_be.id, {(0, 0): float(0x3579)})
        self.assertEqual(bytes(s2.working[0x0010:0x0012]), struct.pack(">H", 0x3579))
        s2.write_table_cells(int_def.id, {(0, 0): float(0x468A)})
        self.assertEqual(bytes(s2.working[0x0014:0x0016]), struct.pack("<H", 0x468A))
        s2.write_table_cells(fl_le.id, {(0, 0): 3.5})
        self.assertEqual(bytes(s2.working[0x0018:0x001C]), struct.pack("<f", 3.5))

        # 3) Same-<romid> conflict: <memmodel endian="..."> overrides <romid><endian> and
        #    per-table endian attributes in both directions.
        smle = pack.by_id("SAME_ROM_MM_WINS_LE")
        smbe = pack.by_id("SAME_ROM_MM_WINS_BE")
        assert smle is not None and smbe is not None
        self.assertEqual((smle.rom_id.endian, smbe.rom_id.endian), ("little", "big"))
        smle_i, smle_f = smle.table_by_name("IntMarkedBE"), smle.table_by_name("FloatMarkedBE")
        smbe_i, smbe_f = smbe.table_by_name("IntMarkedLE"), smbe.table_by_name("FloatMarkedLE")
        assert smle_i is not None and smle_f is not None
        assert smbe_i is not None and smbe_f is not None
        self.assertEqual(
            (smle_i.endian, smle_f.endian, smbe_i.endian, smbe_f.endian),
            ("little", "little", "big", "big"),
        )
        buf3 = bytearray(128)
        buf3[0:4] = b"SMLE"
        struct.pack_into("<H", buf3, 0x0010, 0x1122)
        struct.pack_into("<f", buf3, 0x0014, 1.5)
        s3 = RomSession(smle, bytes(buf3))
        self.assertEqual(s3.read_cell(smle_i.id, 0, 0), float(0x1122))
        self.assertAlmostEqual(s3.read_cell(smle_f.id, 0, 0), 1.5, places=4)
        s3.write_table_cells(smle_i.id, {(0, 0): float(0x3344)})
        self.assertEqual(bytes(s3.working[0x0010:0x0012]), struct.pack("<H", 0x3344))
        s3.write_table_cells(smle_f.id, {(0, 0): 4.25})
        self.assertEqual(bytes(s3.working[0x0014:0x0018]), struct.pack("<f", 4.25))

        # 4) Base/child inheritance and same-xmlid overlay: <memmodel endian="..."> is
        #    inherited independently and is never clobbered by <romid><endian>.
        cml1 = pack.by_id("CHILD_ROMID_BE_UNDER_MM_LE")
        cml2 = pack.by_id("CHILD_MM_LE_UNDER_ROMID_BE")
        ovmm = pack.by_id("OVERLAY_MM")
        assert cml1 is not None and cml2 is not None and ovmm is not None
        self.assertEqual(cml1.rom_id.memmodel, "MCU_CHILD")
        self.assertEqual(
            (cml1.rom_id.endian, cml2.rom_id.endian, ovmm.rom_id.endian),
            ("little", "little", "little"),
        )
        for rom_def, names in (
            (cml1, ("BaseInt", "BaseFloat")),
            (cml2, ("BaseInt", "BaseFloat")),
            (ovmm, ("OvInt", "OvFloat")),
        ):
            for name in names:
                tbl = rom_def.table_by_name(name)
                assert tbl is not None
                self.assertEqual(tbl.endian, "little", f"{rom_def.rom_id.xmlid}:{name}")


if __name__ == "__main__":
    unittest.main()
