"""Unit tests for multi-ROM checksums, pack inheritance, and calibration safety."""

from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path

from nulz.rom import (
    AxisDef,
    BitDef,
    RomDefinition,
    RomDefinitionPack,
    RomIdDef,
    RomSession,
    ScalingDef,
    SwitchStateDef,
    TableDef,
)
from tests._rom_engine_helpers import (
    _subaru_checksum_registry,
)


class TestStep0A2MultiRomAndChecksums(unittest.TestCase):
    def test_pluggable_checksum_providers_reference_vectors(self) -> None:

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
            xml_checksums=(XmlChecksumDef(type="subarudbw", start=0x00, end=0x1F, sum_loc=0x1C),),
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
            xml_checksums=(
                XmlChecksumDef(type="subaru-32bit-denso", extra=(("table_addr", "0x40"),)),
            ),
        )
        tbuf = bytearray(0x80)
        struct.pack_into(">I", tbuf, 0x00, 0x11223344)
        struct.pack_into(">I", tbuf, 0x20, 0x55667788)
        # Entry 0: [0x00, 0x1F] -> checksum @ 0x48; Entry 1: [0x20, 0x3F] -> checksum @ 0x54;
        # terminator 0xFFFFFFFF.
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
        sc_b = ScalingDef(
            name="deg_half", units="deg", expression="x*0.5", to_raw="x*2", format="%.1f"
        )
        sc_rpm = ScalingDef(
            name="rpm", units="RPM", expression="x*50", to_raw="x/50", format="%.0f"
        )
        sc_kpa = ScalingDef(name="kpa", units="kPa", expression="x", to_raw="x", format="%.1f")
        sc_psi = ScalingDef(
            name="psi", units="psi", expression="x*0.145038", to_raw="x/0.145038", format="%.2f"
        )

        def_a = RomDefinition(
            rom_id=RomIdDef("ROMA", 0, "ROMA", file_size=0x80),
            checksum_layout=None,
            tables=(
                TableDef(
                    id="a_ign",
                    type="3D",
                    name="Main Ignition",
                    category="Ignition",
                    description="",
                    address=0x10,
                    storage_type="uint8",
                    endian="big",
                    size_x=2,
                    size_y=2,
                    scaling=sc_a,
                    scalings=(sc_a,),
                ),
                TableDef(
                    id="a_idle",
                    type="2D",
                    name="Idle Target",
                    category="Idle",
                    description="",
                    address=0x20,
                    storage_type="uint8",
                    endian="big",
                    size_x=3,
                    size_y=1,
                    scaling=sc_rpm,
                    scalings=(sc_rpm,),
                    x_axis=AxisDef(
                        name="Coolant",
                        kind="rom",
                        length=3,
                        address=0x28,
                        storage_type="uint8",
                        endian="big",
                        scaling=sc_a,
                        static_values=(),
                        scalings=(sc_a,),
                    ),
                ),
                TableDef(
                    id="a_boost",
                    type="3D",
                    name="Boost Target",
                    category="Boost",
                    description="",
                    address=0x30,
                    storage_type="uint8",
                    endian="big",
                    size_x=3,
                    size_y=3,
                    scaling=sc_kpa,
                    scalings=(sc_kpa, sc_psi),
                ),
                TableDef(
                    id="a_sw",
                    type="Switch",
                    name="Cruise Switch",
                    category="Switches",
                    description="",
                    address=0x40,
                    storage_type="uint8",
                    endian="big",
                    size_x=1,
                    size_y=1,
                    states=(SwitchStateDef("Off", b"\x00"), SwitchStateDef("On", b"\x01")),
                ),
                TableDef(
                    id="a_bw",
                    type="BitwiseSwitch",
                    name="DTC Mask",
                    category="DTC",
                    description="",
                    address=0x44,
                    storage_type="uint8",
                    endian="big",
                    size_x=1,
                    size_y=1,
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
                    id="b_ign_reloc",
                    type="3D",
                    name="Main Ignition",
                    category="Ignition",
                    description="",
                    address=0x50,
                    storage_type="uint8",
                    endian="big",
                    size_x=2,
                    size_y=2,
                    scaling=sc_b,
                    scalings=(sc_b,),
                ),
                TableDef(
                    id="b_idle_reloc",
                    type="2D",
                    name="Idle Target",
                    category="Idle",
                    description="",
                    address=0x58,
                    storage_type="uint8",
                    endian="big",
                    size_x=3,
                    size_y=1,
                    scaling=sc_rpm,
                    scalings=(sc_rpm,),
                    x_axis=AxisDef(
                        name="Coolant",
                        kind="rom",
                        length=3,
                        address=0x60,
                        storage_type="uint8",
                        endian="big",
                        scaling=sc_a,
                        static_values=(),
                        scalings=(sc_a,),
                    ),
                ),
                TableDef(
                    id="b_boost_small",
                    type="3D",
                    name="Boost Target",
                    category="Boost",
                    description="",
                    address=0x68,
                    storage_type="uint8",
                    endian="big",
                    size_x=2,
                    size_y=2,
                    scaling=sc_kpa,
                    scalings=(sc_kpa,),
                ),
                TableDef(
                    id="b_sw_reloc",
                    type="Switch",
                    name="Cruise Switch",
                    category="Switches",
                    description="",
                    address=0x70,
                    storage_type="uint8",
                    endian="big",
                    size_x=1,
                    size_y=1,
                    states=(SwitchStateDef("Off", b"\x00"), SwitchStateDef("On", b"\x01")),
                ),
                TableDef(
                    id="b_bw_reloc",
                    type="BitwiseSwitch",
                    name="DTC Mask",
                    category="DTC",
                    description="",
                    address=0x74,
                    storage_type="uint8",
                    endian="big",
                    size_x=1,
                    size_y=1,
                    bits=(BitDef("P0001", 0), BitDef("P0002", 1)),
                ),
            ),
        )
        pack = RomDefinitionPack(schema_version=1, roms=(def_a, def_b), source_path=None)

        buf_a = bytearray(0x80)
        buf_a[0:4] = b"ROMA"
        buf_a[0x10:0x14] = bytes([10, 12, 14, 16])  # Main Ignition: 10,12,14,16 deg
        buf_a[0x20:0x23] = bytes([14, 16, 18])  # Idle Target: 700, 800, 900 RPM
        buf_a[0x28:0x2B] = bytes([20, 50, 80])  # X axis
        buf_a[0x30:0x39] = bytes([100] * 9)  # Boost 3x3
        buf_a[0x40] = 0x00  # Switch Off
        buf_a[0x44] = 0x01  # P0001=True, P0002=False

        buf_b = bytearray(0x80)
        buf_b[0:4] = b"ROMB"
        buf_b[0x50:0x54] = bytes([24, 28, 32, 36])  # x*0.5 => 12,14,16,18 deg (+2 deg vs ROMA)
        buf_b[0x58:0x5B] = bytes([16, 18, 20])  # Idle Target: 800, 900, 1000 RPM
        buf_b[0x60:0x63] = bytes([25, 55, 85])  # X axis
        buf_b[0x68:0x6C] = bytes([120, 125, 130, 135])  # Boost 2x2
        buf_b[0x70] = 0x01  # Switch On
        buf_b[0x74] = 0x02  # P0001=False, P0002=True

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

            # Cross-ROM copy: 3D (different scaling), 2D (+ X axis), Switch, BitwiseSwitch,
            # mismatched shape.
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
        import stat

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
                    id="t1",
                    type="1D",
                    name="Scalar",
                    category="Main",
                    description="",
                    address=0x10,
                    storage_type="uint8",
                    endian="big",
                    size_x=1,
                    size_y=1,
                    scaling=ScalingDef(name="raw", units="deg", expression="x", to_raw="x"),
                ),
            ),
            xml_checksums=(XmlChecksumDef(type="subarudbw", start=0x00, end=0x3F, sum_loc=0x3C),),
        )
        init_cs = recalculate_rom_definition_checksums(
            b"SAV1" + bytes(0x3C), cs_def, registry=sub_reg
        )
        with tempfile.TemporaryDirectory() as td:
            real_f = Path(td) / "target.bin"
            real_f.write_bytes(init_cs)
            real_f.chmod(0o644)
            sym_f = Path(td) / "link.bin"
            sym_f.symlink_to(real_f)

            s_save = RomSession(cs_def, init_cs, source_path=sym_f, checksum_registry=sub_reg)
            s_save.write_table_cells("t1", {(0, 0): 42.0})
            rep = s_save.verify_checksums()
            assert rep is not None
            self.assertFalse(rep.valid)
            s_save.save()
            self.assertTrue(sym_f.is_symlink())
            self.assertEqual(stat.S_IMODE(real_f.stat().st_mode), 0o644)
            self.assertEqual(bytes(s_save.working), real_f.read_bytes())
            rep = s_save.verify_checksums()
            assert rep is not None
            self.assertTrue(rep.valid)
            self.assertFalse(s_save.is_dirty)
            s_save.undo()
            self.assertTrue(s_save.is_dirty)
            self.assertEqual(bytes(s_save.working), init_cs)
            self.assertEqual(s_save.modified_byte_count(), 0)
            rep = s_save.verify_checksums()
            assert rep is not None
            self.assertTrue(rep.valid)
            s_save.redo()
            self.assertFalse(s_save.is_dirty)
            rep = s_save.verify_checksums()
            assert rep is not None
            self.assertTrue(rep.valid)
            # Reverting the sole edited table after save also restores checksum bytes to stock.
            self.assertTrue(s_save.revert_table("t1"))
            self.assertEqual(bytes(s_save.working), init_cs)
            self.assertEqual(s_save.modified_byte_count(), 0)
            rep = s_save.verify_checksums()
            assert rep is not None
            self.assertTrue(rep.valid)

        # 5. Cross-ROM unit alignment, mismatch rejection, atomic undo, duplicate names,
        # bloblist, NaN diff, and rename_session.
        sc_kpa = ScalingDef(name="kpa", units="kPa", expression="x", to_raw="x")
        sc_psi = ScalingDef(name="psi", units="psi", expression="x*0.145038", to_raw="x/0.145038")
        sc_deg = ScalingDef(name="deg", units="deg", expression="x", to_raw="x")
        sc_inv = ScalingDef(name="inv", units="ms", expression="1000/x", to_raw="1000/x")

        d_u1 = RomDefinition(
            rom_id=RomIdDef("U1", 0, "U1", file_size=0x80),
            checksum_layout=None,
            tables=(
                TableDef(
                    id="boost_u1",
                    type="1D",
                    name="Boost",
                    category="Turbo",
                    description="",
                    address=0x10,
                    storage_type="uint8",
                    endian="big",
                    size_x=1,
                    size_y=1,
                    scaling=sc_kpa,
                    scalings=(sc_kpa, sc_psi),
                ),
                TableDef(
                    id="bank1",
                    type="1D",
                    name="Cam Map",
                    category="VTC",
                    description="",
                    address=0x14,
                    storage_type="uint8",
                    endian="big",
                    size_x=1,
                    size_y=1,
                    scaling=sc_deg,
                ),
                TableDef(
                    id="bank2",
                    type="1D",
                    name="Cam Map",
                    category="VTC",
                    description="",
                    address=0x18,
                    storage_type="uint8",
                    endian="big",
                    size_x=1,
                    size_y=1,
                    scaling=sc_deg,
                ),
                TableDef(
                    id="blob1",
                    type="1D",
                    name="Blob",
                    category="Raw",
                    description="",
                    address=0x20,
                    storage_type="bloblist",
                    endian="big",
                    size_x=1,
                    size_y=1,
                ),
                TableDef(
                    id="nan_t",
                    type="1D",
                    name="InvMap",
                    category="Fuel",
                    description="",
                    address=0x24,
                    storage_type="uint8",
                    endian="big",
                    size_x=1,
                    size_y=1,
                    scaling=sc_inv,
                ),
                TableDef(
                    id="bw_u1",
                    type="BitwiseSwitch",
                    name="Flags",
                    category="DTC",
                    description="",
                    address=0x28,
                    storage_type="uint8",
                    endian="big",
                    size_x=1,
                    size_y=1,
                    bits=(BitDef("P0420", 0), BitDef("P0430", 1)),
                ),
                TableDef(
                    id="t2d_u1",
                    type="2D",
                    name="Curve",
                    category="Idle",
                    description="",
                    address=0x30,
                    storage_type="uint8",
                    endian="big",
                    size_x=2,
                    size_y=1,
                    scaling=sc_deg,
                    x_axis=AxisDef(
                        kind="rom",
                        name="X",
                        length=2,
                        address=0x34,
                        storage_type="uint8",
                        endian="big",
                        scaling=sc_deg,
                        static_values=(),
                        scalings=(sc_deg,),
                    ),
                ),
            ),
        )
        d_u2 = RomDefinition(
            rom_id=RomIdDef("U2", 0, "U2", file_size=0x80),
            checksum_layout=None,
            tables=(
                TableDef(
                    id="boost_u2",
                    type="1D",
                    name="Boost",
                    category="Turbo",
                    description="",
                    address=0x10,
                    storage_type="uint8",
                    endian="big",
                    size_x=1,
                    size_y=1,
                    scaling=sc_kpa,
                    scalings=(sc_kpa, sc_psi),
                ),
                TableDef(
                    id="bank1",
                    type="1D",
                    name="Cam Map",
                    category="VTC",
                    description="",
                    address=0x14,
                    storage_type="uint8",
                    endian="big",
                    size_x=1,
                    size_y=1,
                    scaling=sc_deg,
                ),
                TableDef(
                    id="bank2",
                    type="1D",
                    name="Cam Map",
                    category="VTC",
                    description="",
                    address=0x18,
                    storage_type="uint8",
                    endian="big",
                    size_x=1,
                    size_y=1,
                    scaling=sc_deg,
                ),
                TableDef(
                    id="nan_t2",
                    type="1D",
                    name="InvMap",
                    category="Fuel",
                    description="",
                    address=0x24,
                    storage_type="uint8",
                    endian="big",
                    size_x=1,
                    size_y=1,
                    scaling=sc_inv,
                ),
                TableDef(
                    id="bw_u2",
                    type="BitwiseSwitch",
                    name="Flags",
                    category="DTC",
                    description="",
                    address=0x28,
                    storage_type="uint8",
                    endian="big",
                    size_x=1,
                    size_y=1,
                    bits=(BitDef("p0420", 0), BitDef("p0430", 1)),
                ),
                TableDef(
                    id="t2d_u2",
                    type="2D",
                    name="Curve",
                    category="Idle",
                    description="",
                    address=0x30,
                    storage_type="uint8",
                    endian="big",
                    size_x=2,
                    size_y=1,
                    scaling=sc_deg,
                    x_axis=AxisDef(
                        kind="rom",
                        name="X",
                        length=2,
                        address=0x34,
                        storage_type="uint8",
                        endian="big",
                        scaling=sc_deg,
                        static_values=(),
                        scalings=(sc_deg,),
                    ),
                ),
            ),
        )
        bu1 = bytearray(0x80)
        bu1[0x10] = 100
        bu1[0x14] = 10
        bu1[0x18] = 20
        bu1[0x24] = 10  # 1000/10 = 100.0
        bu1[0x28] = 0x00
        bu1[0x30:0x32] = bytes([5, 6])
        bu1[0x34:0x36] = bytes([10, 20])
        bu2 = bytearray(bu1)
        bu2[0x14] = 15
        bu2[0x18] = 35  # Bank 2 differs by +15
        bu2[0x24] = 0  # 1000/0 -> NaN!
        bu2[0x28] = 0x03  # Both bits ON (lowercase names in U2)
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

        # Unit alignment: U1 in psi vs U2 in kPa -> delta == 0, copy preserves 100 kPa.
        su1.set_table_scaling("boost_u1", "psi")
        delta_val = compute_view_matrix(su1, "boost_u1", "delta")[0][0]
        assert delta_val is not None
        self.assertAlmostEqual(delta_val, 0.0, places=4)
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

        # set_compare_session(None) clears compare; close_session preserves unrelated file compare.
        su1.compare_bytes = bytes(bu2)
        su1.compare_session = None
        su1.compare_label = "file.bin"
        mgr.close_session(id2)
        self.assertIsNotNone(su1.compare_bytes)
        su1.set_compare_session(None)
        self.assertFalse(su1.has_compare)
        self.assertIsNone(su1.compare_bytes)


if __name__ == "__main__":
    unittest.main()
