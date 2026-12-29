"""Hardening tests for multi-ROM checksums, atomic I/O, undo/redo, and diffs."""

from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path

from nulz.rom import (
    AxisDef,
    BitDef,
    RomDefinition,
    RomIdDef,
    RomSession,
    ScalingDef,
    TableDef,
    compute_diff_summary,
)
from nulz.rom.checksums import (
    Subaru32BitDensoChecksumProvider,
)
from tests._rom_engine_helpers import (
    _subaru_checksum_registry,
)


class TestMultiRomHardeningAndAtomicIo(unittest.TestCase):
    def test_step0a2_round2_hardening_invariants(self) -> None:
        """Regression tests for v14.5.2 checksums, scaling, table matching, and cross-ROM ops."""
        from nulz.rom.checksums import (
            ChecksumError,
        )
        from nulz.rom.defs import XmlChecksumDef
        from nulz.rom.engine import (
            match_compatible_scaling,
            match_table_in_definition,
        )
        from nulz.rom.manager import RomSessionManager, copy_table_between_sessions
        from nulz.rom.ops import compute_diff_summary

        # 1. Subaru32BitDenso: explicit empty/invalid tableaddr or bad count raises ChecksumError
        # (no 0xFFBA0 fallback).
        sub_prov = Subaru32BitDensoChecksumProvider()
        empty_tbl_def = RomDefinition(
            rom_id=RomIdDef("SUBE", 0, "SUBE", file_size=0x100000),
            checksum_layout=None,
            tables=(),
            xml_checksums=(
                XmlChecksumDef(type="subarudbw", extra=(("tableaddr", "0x100"), ("count", "4"))),
            ),
        )
        sub_img = bytearray(0x100000)
        struct.pack_into(">II", sub_img, 0xFFBA0, 0x0, 0x100)  # sentinel trap at default tail
        with self.assertRaises(ChecksumError):
            sub_prov.verify(bytes(sub_img), empty_tbl_def)

        bad_cnt_def = RomDefinition(
            rom_id=RomIdDef("SUBC", 0, "SUBC", file_size=0x100000),
            checksum_layout=None,
            tables=(),
            xml_checksums=(
                XmlChecksumDef(type="subarudbw", extra=(("tableaddr", "0x100"), ("count", "abc"))),
            ),
        )
        self.assertFalse(sub_prov.can_handle(bad_cnt_def))
        with self.assertRaises(ChecksumError):
            sub_prov.verify(bytes(sub_img), bad_cnt_def)

        # 2. match_table_in_definition pairs renamed tables by stable ID when types match,
        # and rejects incompatible table types even when they share an ID.
        d_id1 = RomDefinition(
            rom_id=RomIdDef("M1", 0, "M1", file_size=0x40),
            checksum_layout=None,
            tables=(
                TableDef(
                    id="t1",
                    type="1D",
                    name="Map 1 - Ignition Timing",
                    category="Ign",
                    description="",
                    address=0x10,
                    storage_type="uint8",
                    endian="big",
                    size_x=1,
                    size_y=1,
                ),
            ),
        )
        d_id2 = RomDefinition(
            rom_id=RomIdDef("M2", 0, "M2", file_size=0x40),
            checksum_layout=None,
            tables=(
                TableDef(
                    id="t1",
                    type="1D",
                    name="Ignition Timing",
                    category="Ign",
                    description="",
                    address=0x10,
                    storage_type="uint8",
                    endian="big",
                    size_x=1,
                    size_y=1,
                ),
            ),
        )
        d_id_incompat = RomDefinition(
            rom_id=RomIdDef("M3", 0, "M3", file_size=0x40),
            checksum_layout=None,
            tables=(
                TableDef(
                    id="t1",
                    type="3D",
                    name="Ignition Timing 3D",
                    category="Ign",
                    description="",
                    address=0x10,
                    storage_type="uint8",
                    endian="big",
                    size_x=2,
                    size_y=2,
                ),
            ),
        )
        self.assertEqual(match_table_in_definition(d_id1.tables[0], d_id2), d_id2.tables[0])
        self.assertIsNone(match_table_in_definition(d_id1.tables[0], d_id_incompat))

        # 3. match_compatible_scaling rejects percent-scaled (0.0%) vs non-percent-scaled (%)
        # and keeps raw consistent.
        sc_pct_df = ScalingDef(
            name="p_df", units="%", expression="x/255", to_raw="x*255", format="0.0%"
        )
        sc_pct_100 = ScalingDef(
            name="p_100", units="%", expression="x*100/255", to_raw="x*255/100", format="0.0"
        )
        self.assertIsNone(match_compatible_scaling((sc_pct_100,), sc_pct_100, sc_pct_df))

        sc_deg_named_raw = ScalingDef(name="raw", units="deg", expression="x", to_raw="x")
        sc_deg_half = ScalingDef(name="deg", units="deg", expression="x*0.5", to_raw="x*2")
        s_raw1 = RomSession(
            RomDefinition(
                rom_id=RomIdDef("R1", 0, "R1", file_size=0x40),
                checksum_layout=None,
                tables=(
                    TableDef(
                        id="t",
                        type="1D",
                        name="T",
                        category="C",
                        description="",
                        address=0x10,
                        storage_type="uint8",
                        endian="big",
                        size_x=1,
                        size_y=1,
                        scaling=sc_deg_named_raw,
                    ),
                ),
            ),
            bytes(0x40),
        )
        s_raw2 = RomSession(
            RomDefinition(
                rom_id=RomIdDef("R2", 0, "R2", file_size=0x40),
                checksum_layout=None,
                tables=(
                    TableDef(
                        id="t",
                        type="1D",
                        name="T",
                        category="C",
                        description="",
                        address=0x10,
                        storage_type="uint8",
                        endian="big",
                        size_x=1,
                        size_y=1,
                        scaling=sc_deg_half,
                    ),
                ),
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

        # 4. Static source axis with multiple scalings does NOT corrupt target ROM axis when
        # target is switched to psi.
        sc_kpa = ScalingDef(name="kpa", units="kPa", expression="x", to_raw="x")
        sc_psi = ScalingDef(name="psi", units="psi", expression="x*0.145038", to_raw="x/0.145038")
        d_st_src = RomDefinition(
            rom_id=RomIdDef("ST1", 0, "ST1", file_size=0x40),
            checksum_layout=None,
            tables=(
                TableDef(
                    id="c1",
                    type="2D",
                    name="Boost",
                    category="Turbo",
                    description="",
                    address=0x10,
                    storage_type="uint8",
                    endian="big",
                    size_x=2,
                    size_y=1,
                    scaling=sc_kpa,
                    x_axis=AxisDef(
                        kind="static",
                        name="X",
                        length=2,
                        address=None,
                        storage_type=None,
                        endian="big",
                        scaling=sc_kpa,
                        static_values=(100.0, 200.0),
                        scalings=(sc_kpa, sc_psi),
                    ),
                ),
            ),
        )
        d_st_dst = RomDefinition(
            rom_id=RomIdDef("ST2", 0, "ST2", file_size=0x40),
            checksum_layout=None,
            tables=(
                TableDef(
                    id="c2",
                    type="2D",
                    name="Boost",
                    category="Turbo",
                    description="",
                    address=0x10,
                    storage_type="uint8",
                    endian="big",
                    size_x=2,
                    size_y=1,
                    scaling=sc_kpa,
                    x_axis=AxisDef(
                        kind="rom",
                        name="X",
                        length=2,
                        address=0x20,
                        storage_type="uint16",
                        endian="big",
                        scaling=sc_kpa,
                        static_values=(),
                        scalings=(sc_kpa, sc_psi),
                    ),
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

        # 5. Symmetric shape-mismatch diff + non-Switch bloblist diff +
        # rename_session compare_path/revision sync.
        d_sm = RomDefinition(
            rom_id=RomIdDef("SM", 0, "SM", file_size=0x80),
            checksum_layout=None,
            tables=(
                TableDef(
                    id="m",
                    type="3D",
                    name="Map",
                    category="C",
                    description="",
                    address=0x10,
                    storage_type="uint8",
                    endian="big",
                    size_x=2,
                    size_y=2,
                ),
                TableDef(
                    id="bl",
                    type="1D",
                    name="RawBlob",
                    category="C",
                    description="",
                    address=0x40,
                    storage_type="bloblist",
                    endian="big",
                    size_x=2,
                    size_y=1,
                ),
            ),
        )
        d_bg = RomDefinition(
            rom_id=RomIdDef("BG", 0, "BG", file_size=0x80),
            checksum_layout=None,
            tables=(
                TableDef(
                    id="m",
                    type="3D",
                    name="Map",
                    category="C",
                    description="",
                    address=0x10,
                    storage_type="uint8",
                    endian="big",
                    size_x=4,
                    size_y=4,
                ),
                TableDef(
                    id="bl",
                    type="1D",
                    name="RawBlob",
                    category="C",
                    description="",
                    address=0x40,
                    storage_type="bloblist",
                    endian="big",
                    size_x=2,
                    size_y=1,
                ),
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

        # 6. Axis-only copy reports cells_copied == 0; rename_session updates compare_path
        # and bumps peer revision.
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
                    id="bwm",
                    type="BitwiseSwitch",
                    name="Flags",
                    category="C",
                    description="",
                    address=0x10,
                    storage_type="uint8",
                    endian="big",
                    size_x=1,
                    size_y=1,
                    mirrors=(0x14,),
                    bits=(BitDef("B0", 0),),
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
                TableDef(
                    id="t1",
                    type="1D",
                    name="T1",
                    category="C",
                    description="",
                    address=0x08,
                    storage_type="uint8",
                    endian="big",
                    size_x=1,
                    size_y=1,
                ),
                TableDef(
                    id="t2",
                    type="1D",
                    name="T2",
                    category="C",
                    description="",
                    address=0x09,
                    storage_type="uint8",
                    endian="big",
                    size_x=1,
                    size_y=1,
                ),
            ),
            xml_checksums=(XmlChecksumDef(type="subarudbw", start=0x00, end=0x3F, sum_loc=0x3C),),
        )
        stock_cs = recalculate_rom_definition_checksums(
            bytes(b"SUBS" + bytes(0x3C)), d_cs, registry=sub_reg
        )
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
            rep = s.verify_checksums()
            assert rep is not None
            self.assertTrue(rep.valid)
            # Final undo returns cleanly to stock with valid stock checksums.
            self.assertIsNotNone(s.undo())
            self.assertEqual(bytes(s.working), stock_cs)
            self.assertEqual(s.modified_byte_count(), 0)
            rep = s.verify_checksums()
            assert rep is not None
            self.assertTrue(rep.valid)

            # 2. undo_short_term() after save_as() restores save-synced checksum bytes to stock.
            s2 = RomSession(d_cs, stock_cs, source_path=p, checksum_registry=sub_reg)
            s2.write_table_cells("t1", {(0, 0): 33.0})
            s2.save_as(p)
            self.assertTrue(s2.undo_short_term("t1"))
            self.assertEqual(s2.modified_table_counts(), {})
            self.assertEqual(s2.modified_byte_count(), 0)
            self.assertEqual(bytes(s2.working), stock_cs)
            rep2 = s2.verify_checksums()
            assert rep2 is not None
            self.assertTrue(rep2.valid)

        # 3. Subaru 32-bit rejects empty/whitespace tableaddr and invalid count even without it.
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

        # 4. RomSessionManager.open_image(reuse_existing=True) matches exact RomDefinition
        # across multiple entries.
        d_a1 = RomDefinition(
            rom_id=RomIdDef("DA", 0, "DA", file_size=0x40),
            checksum_layout=None,
            tables=(
                TableDef(
                    id="t1",
                    type="1D",
                    name="T1",
                    category="C",
                    description="",
                    address=0x10,
                    storage_type="uint8",
                    endian="big",
                    size_x=1,
                    size_y=1,
                ),
            ),
        )
        d_a2 = RomDefinition(
            rom_id=RomIdDef("DA", 0, "DA", file_size=0x40),
            checksum_layout=None,
            tables=(
                TableDef(
                    id="t2",
                    type="1D",
                    name="T2",
                    category="C",
                    description="",
                    address=0x14,
                    storage_type="uint8",
                    endian="big",
                    size_x=1,
                    size_y=1,
                ),
            ),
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
        """Multi-segment Switch patches disjoint ROM regions atomically with Undo/Redo & diff."""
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
        stock[desc_addr + 12 : desc_addr + 16] = b"\xde\xad\xbe\xef"
        stock[attr_addr - 2 : attr_addr] = b"\xca\xfe"
        stock[attr_addr + 2 : attr_addr + 4] = b"\xba\xbe"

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
        self.assertEqual(bytes(sess.working[desc_addr + 12 : desc_addr + 16]), b"\xde\xad\xbe\xef")
        self.assertEqual(bytes(sess.working[attr_addr - 2 : attr_addr]), b"\xca\xfe")
        self.assertEqual(bytes(sess.working[attr_addr + 2 : attr_addr + 4]), b"\xba\xbe")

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
                    data=b"\x01\x02\x03\x04\xaa\xbb",
                    segments=((0x100, b"\x01\x02\x03\x04"), (0x102, b"\xaa\xbb")),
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

    def test_save_session_as_handles_path_collisions_and_preserves_invariants(self) -> None:
        """RomSessionManager.save_session_as enforces unique source_path and preserves undo."""
        from nulz.rom import RomPathCollisionError, RomSessionManager, SaveSessionAsResult
        from nulz.rom.checksums import recalculate_rom_definition_checksums
        from nulz.rom.defs import RomDefinitionPack, XmlChecksumDef

        sub_reg = _subaru_checksum_registry()
        defn = RomDefinition(
            rom_id=RomIdDef("COLL", 0, "COLL", file_size=0x40),
            checksum_layout=None,
            tables=(
                TableDef(
                    id="t1",
                    type="1D",
                    name="T1",
                    category="C",
                    description="",
                    address=0x08,
                    storage_type="uint8",
                    endian="big",
                    size_x=1,
                    size_y=1,
                ),
            ),
            xml_checksums=(XmlChecksumDef(type="subarudbw", start=0x00, end=0x3F, sum_loc=0x3C),),
        )
        stock_a = recalculate_rom_definition_checksums(
            b"COLL" + bytes(0x3C), defn, registry=sub_reg
        )
        raw_b = bytearray(stock_a)
        raw_b[0x08] = 0x55
        stock_b = recalculate_rom_definition_checksums(bytes(raw_b), defn, registry=sub_reg)
        pack = RomDefinitionPack(schema_version=1, source_path=None, roms=(defn,))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_a = root / "stock.bin"
            p_b = root / "tune_v1.bin"
            p_c = root / "peer.bin"
            p_new = root / "tune_v2.bin"
            sub_dir = root / "sub"
            sub_dir.mkdir()
            p_sub_same_name = sub_dir / "tune_v1.bin"

            p_a.write_bytes(stock_a)
            p_b.write_bytes(stock_b)
            p_c.write_bytes(stock_a)

            mgr = RomSessionManager(checksum_registry=sub_reg)
            sid_a, sess_a = mgr.open_image(p_a, pack, activate=True)
            sid_b, sess_b = mgr.open_image(p_b, pack, activate=False)
            sid_c, sess_c = mgr.open_image(p_c, pack, activate=False)

            # Attach compare links: A compares against B; C compares against A.
            mgr.set_compare_session(sid_a, sid_b)
            mgr.set_compare_session(sid_c, sid_a)

            sess_a.write_table_cells("t1", {(0, 0): 42.0})
            self.assertTrue(sess_a.is_dirty)

            # 1) Default on_collision="error" rejects overwriting an open session path before I/O.
            self.assertEqual([e.session_id for e in mgr.find_path_conflicts(p_b)], [sid_b])
            self.assertEqual(mgr.find_path_conflicts(p_b, exclude_session_id=sid_b), ())
            with self.assertRaises(RomPathCollisionError) as ctx:
                mgr.save_session_as(sid_a, p_b)
            self.assertEqual(ctx.exception.path, p_b.resolve())
            self.assertEqual([e.session_id for e in ctx.exception.conflicting_sessions], [sid_b])
            # Disk and sessions remain completely untouched on collision rejection.
            self.assertEqual(p_b.read_bytes(), stock_b)
            self.assertEqual(sess_a.source_path, p_a)
            self.assertTrue(mgr.has_session(sid_b))
            self.assertTrue(sess_a.has_compare)

            # 2) Same basename in a different directory is NOT a source_path collision.
            res_sub = mgr.save_session_as(sid_a, p_sub_same_name)
            self.assertIsInstance(res_sub, SaveSessionAsResult)
            self.assertEqual(res_sub.closed_conflicts, ())
            self.assertEqual(sess_a.source_path, p_sub_same_name.resolve())
            self.assertEqual(res_sub.label, "tune_v1.bin (2)")
            self.assertFalse(sess_a.is_dirty)
            self.assertTrue(mgr.has_session(sid_b))
            self.assertEqual(sess_c.compare_path, p_sub_same_name.resolve())
            self.assertIn("tune_v1.bin (2)", sess_c.compare_label)

            # 3) Error during write (directory target) leaves conflicting session intact.
            with self.assertRaises(OSError):
                mgr.save_session_as(sid_a, sub_dir, on_collision="replace")
            self.assertTrue(mgr.has_session(sid_b))

            # 4) on_collision="replace" overwrites p_b, closes sid_b, clears A's compare link to B,
            #    reclaims clean label "tune_v1.bin", updates C's compare_path, and preserves undo.
            sess_a.write_table_cells("t1", {(0, 0): 77.0})
            res_rep = mgr.save_session_as(sid_a, p_b, on_collision="replace")
            self.assertEqual(res_rep.path.resolve(), p_b.resolve())
            self.assertEqual([e.session_id for e in res_rep.closed_conflicts], [sid_b])
            self.assertEqual(res_rep.label, "tune_v1.bin")
            self.assertFalse(mgr.has_session(sid_b))
            self.assertEqual(mgr.find_path_conflicts(p_b, exclude_session_id=sid_a), ())
            self.assertEqual(sess_a.source_path, p_b.resolve())
            self.assertFalse(sess_a.is_dirty)
            self.assertFalse(sess_a.has_compare)
            self.assertEqual(sess_c.compare_path, p_b.resolve())
            self.assertIn("tune_v1.bin", sess_c.compare_label)
            self.assertNotIn("(2)", sess_c.compare_label)
            # Checksum recalculated and synced, stock_bytes baseline and Undo preserved.
            report = sess_a.verify_checksums(source="current")
            self.assertIsNotNone(report)
            assert report is not None
            self.assertTrue(report.valid)
            self.assertEqual(p_b.read_bytes(), bytes(sess_a.working))
            self.assertEqual(sess_a.stock_bytes, stock_a)
            self.assertTrue(sess_a.can_undo)
            sess_a.undo()
            self.assertEqual(sess_a.working[0x08], 42)
            self.assertTrue(sess_a.is_dirty)
            self.assertEqual(sess_a.source_path, p_b.resolve())

            # 5) Saving a non-active session onto the active session's path promotes the saved one.
            mgr.set_active(sid_c)
            self.assertEqual(mgr.active_session_id, sid_c)
            res_takeover = mgr.save_session_as(sid_a, p_c, on_collision="replace")
            self.assertEqual([e.session_id for e in res_takeover.closed_conflicts], [sid_c])
            self.assertEqual(mgr.active_session_id, sid_a)
            self.assertEqual(len(mgr), 1)

            # 6) Detached export_file leaves source_path, label, and is_dirty untouched.
            sess_a.write_table_cells("t1", {(0, 0): 99.0})
            self.assertTrue(sess_a.is_dirty)
            out_detached = sess_a.export_file(p_new, recalculate_checksums=True)
            self.assertTrue(out_detached.is_file())
            self.assertEqual(sess_a.source_path, p_c.resolve())
            self.assertTrue(sess_a.is_dirty)
            self.assertEqual(mgr.entry(sid_a).label, "peer.bin")
            self.assertEqual(sess_b.source_path, p_b)  # closed session object not mutated

            # 7) Explicit session_id allowlist blocks unapproved open sessions before any disk I/O.
            p_d = root / "guard.bin"
            p_d.write_bytes(stock_b)
            sid_d, _ = mgr.open_image(p_d, pack, activate=False)
            with self.assertRaises(RomPathCollisionError) as unapproved_ctx:
                mgr.save_session_as(
                    sid_a,
                    p_d,
                    on_collision=frozenset({"non-matching-id"}),
                )
            self.assertEqual(
                [e.session_id for e in unapproved_ctx.exception.conflicting_sessions], [sid_d]
            )
            self.assertEqual(p_d.read_bytes(), stock_b)
            self.assertTrue(mgr.has_session(sid_d))
            self.assertEqual(sess_a.source_path, p_c.resolve())
            self.assertEqual(mgr.entry(sid_a).label, "peer.bin")

            # 8) Case-insensitive collision detection catches deleted open files BEFORE write.
            from nulz.rom.manager_paths import is_case_insensitive_dir

            if is_case_insensitive_dir(root):
                p_del = root / "deleted_case.bin"
                p_del.write_bytes(stock_b)
                sid_del, _ = mgr.open_image(p_del, pack, activate=False)
                p_del.unlink()
                p_del_upper = root / "DELETED_CASE.BIN"
                self.assertEqual(
                    [e.session_id for e in mgr.find_path_conflicts(p_del_upper)], [sid_del]
                )
                with self.assertRaises(RomPathCollisionError):
                    mgr.save_session_as(sid_a, p_del_upper, on_collision="error")
                self.assertFalse(p_del_upper.exists())
                self.assertEqual(sess_a.source_path, p_c.resolve())
                self.assertEqual(mgr.entry(sid_a).label, "peer.bin")
                self.assertTrue(sess_a.is_dirty)
                mgr.close_session(sid_del)

            # 9) Tilde paths (~/) expand identically for collision checks and atomic write.
            import os
            from unittest import mock

            home_dir = root / "fake_home"
            home_dir.mkdir()
            home_rom = home_dir / "home_tune.bin"
            home_rom.write_bytes(stock_b)
            cwd_dir = root / "work_cwd"
            cwd_dir.mkdir()
            prev_cwd = Path.cwd()
            try:
                os.chdir(cwd_dir)
                with mock.patch.dict(os.environ, {"HOME": str(home_dir)}):
                    sid_h, _ = mgr.open_image(home_rom, pack, activate=False)
                    res_tilde = mgr.save_session_as(
                        sid_a,
                        "~/home_tune.bin",
                        on_collision=frozenset({sid_h}),
                    )
                    self.assertEqual(res_tilde.path.resolve(), home_rom.resolve())
                    self.assertEqual(sess_a.source_path, home_rom.resolve())
                    self.assertEqual(home_rom.read_bytes(), bytes(sess_a.working))
                    self.assertFalse((cwd_dir / "~").exists())
                    self.assertFalse(mgr.has_session(sid_h))
            finally:
                os.chdir(prev_cwd)


if __name__ == "__main__":
    unittest.main()
