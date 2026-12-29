"""Unit tests for Subaru 32-bit Denso Checksum Fix synthesis and protection."""

from __future__ import annotations

import struct
import tempfile
import unittest
from pathlib import Path

from nulz.rom import (
    RomDefinition,
    RomIdDef,
    RomSession,
)
from nulz.rom.checksums import (
    SUBARU_32BIT_MAGIC,
    Subaru32BitDensoChecksumProvider,
)
from nulz.rom.defs import XmlChecksumDef
from nulz.rom.romraider_xml import parse_romraider_xml
from tests._rom_engine_helpers import _subaru_checksum_registry


def _hex_zeros(byte_len: int) -> str:
    return " ".join(["00"] * byte_len)


def _build_subaru_rom_image(
    size: int,
    *,
    internal_id_addr: int,
    internal_id: bytes,
    table_addr: int,
    regions: list[tuple[int, int]],
    seed_offset: int = 0x2000,
    trailing_sentinel: bool = False,
) -> bytearray:
    buf = bytearray(size)
    buf[internal_id_addr : internal_id_addr + len(internal_id)] = internal_id
    struct.pack_into(">I", buf, seed_offset, 0x11223344)
    for idx, (start, end_incl) in enumerate(regions):
        off = table_addr + idx * 12
        struct.pack_into(">III", buf, off, start, end_incl, 0)
    term_off = table_addr + len(regions) * 12
    if trailing_sentinel:
        # Non-terminator garbage right after the declared descriptor entries to verify
        # count bounds prevent reading past the Checksum Fix byte range.
        struct.pack_into(">III", buf, term_off, 0xDEADBEEF, 0xCAFEBABE, 0x12345678)
    elif term_off + 12 <= size:
        struct.pack_into(">III", buf, term_off, 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF)
    return buf


class TestSubaruChecksumFix(unittest.TestCase):
    def test_1mib_subaru_checksum_fix_synthesis_0xffb80_and_session_roundtrip(self) -> None:
        state_hex = _hex_zeros(14 * 12)
        for sizey_attr in ('sizey="1"', 'sizey="14"', 'sizey="168"', ""):
            with self.subTest(sizey_attr=sizey_attr):
                xml = f"""
                <roms>
                  <rom>
                    <romid>
                      <xmlid>32BITBASE</xmlid>
                      <make>Subaru</make>
                      <memmodel>SH7058</memmodel>
                      <filesize>1024kb</filesize>
                    </romid>
                    <table type="Switch" name="Checksum Fix" category="Checksum Fix" sizey="1">
                      <description>Descriptor table metadata</description>
                      <state name="enabled" data="{state_hex}"/>
                      <state name="disabled" data="{state_hex}"/>
                    </table>
                    <table type="1D" name="Rev Limit" category="Fuel" storagetype="uint16">
                      <scaling units="RPM" expression="x" to_byte="x" format="0"/>
                    </table>
                    <table type="Switch" name="Valet Mode" category="Misc" storagetype="bloblist">
                      <state name="Off" data="00 00"/>
                      <state name="On" data="01 01"/>
                    </table>
                  </rom>
                  <rom base="32BITBASE">
                    <romid>
                      <xmlid>AZ1G202G</xmlid>
                      <internalidaddress>2004</internalidaddress>
                      <internalidstring>AZ1G202G</internalidstring>
                    </romid>
                    <table name="Checksum Fix" storageaddress="0xFFB80" {sizey_attr}/>
                    <table name="Rev Limit" storageaddress="0x2000"/>
                    <table name="Valet Mode" storageaddress="0x2100"/>
                  </rom>
                </roms>
                """
                pack = parse_romraider_xml(xml)
                rdef = pack.by_id("AZ1G202G")
                assert rdef is not None
                self.assertEqual(rdef.rom_id.checksum_module, "")
                self.assertIsNone(rdef.table_by_name("Checksum Fix"))
                self.assertIsNotNone(rdef.table_by_name("Rev Limit"))
                self.assertIsNotNone(rdef.table_by_name("Valet Mode"))

                self.assertEqual(
                    rdef.xml_checksums,
                    (
                        XmlChecksumDef(
                            type="subarudbw",
                            extra=(("tableaddr", "0xFFB80"), ("count", "14")),
                        ),
                    ),
                )

                reg = _subaru_checksum_registry()
                prov = Subaru32BitDensoChecksumProvider()
                self.assertTrue(prov.can_handle(rdef))

                # Populate all 14 entries starting at 0xFFB80 (0xFFB80..0xFFC27) with a
                # non-terminator sentinel at 0xFFC28 to confirm count=14 caps scanning.
                regions = [(0x0000 + i * 0x1000, 0x0FFF + i * 0x1000) for i in range(14)]
                raw_img = _build_subaru_rom_image(
                    0x100000,
                    internal_id_addr=0x2004,
                    internal_id=b"AZ1G202G",
                    table_addr=0xFFB80,
                    regions=regions,
                    trailing_sentinel=True,
                )
                valid_img = prov.recalculate(bytes(raw_img), rdef)
                report = prov.verify(valid_img, rdef)
                self.assertTrue(report.valid)
                self.assertEqual(len(report.domains), 14)
                # Confirm 32-bit modular sum equals SUBARU_32BIT_MAGIC for entry 2 (0x2000).
                start2, end2_incl = regions[2]
                sum2 = (
                    sum(struct.unpack_from(">1024I", valid_img, start2))
                    + struct.unpack_from(">I", valid_img, 0xFFB80 + 2 * 12 + 8)[0]
                ) & 0xFFFFFFFF
                self.assertEqual(sum2, SUBARU_32BIT_MAGIC)
                self.assertEqual(end2_incl - start2 + 1, 0x1000)

                session = RomSession(rdef, valid_img, checksum_registry=reg)
                self.assertTrue(session.has_checksum_provider)
                self.assertFalse(any("manual-override" in w.lower() for w in session.warnings))

                rev_tbl = rdef.table_by_name("Rev Limit")
                assert rev_tbl is not None
                session.write_table_cells(rev_tbl.id, {(0, 0): 7200.0})
                pre_rep = session.verify_checksums()
                assert pre_rep is not None
                self.assertFalse(pre_rep.valid)

                with tempfile.TemporaryDirectory() as tmpdir:
                    out_path = Path(tmpdir) / "az1g202g.bin"
                    session.save_as(out_path, recalculate_checksums=True)
                    post_rep = session.verify_checksums()
                    assert post_rep is not None
                    self.assertTrue(post_rep.valid)
                    self.assertEqual(out_path.read_bytes(), bytes(session.working))

    def test_512kib_subaru_checksum_fix_and_offset_adjustment(self) -> None:
        state_hex = _hex_zeros(12 * 12)
        xml = f"""
        <roms>
          <rom>
            <romid>
              <xmlid>SUB512</xmlid>
              <internalidaddress>3000</internalidaddress>
              <internalidstring>SUB512</internalidstring>
              <make>Subaru</make>
              <filesize>512kb</filesize>
              <offset>0x1000</offset>
            </romid>
            <table type="Switch" name="  checksum fix  " storageaddress="0x80B80">
              <state name="enabled" data="{state_hex}"/>
            </table>
          </rom>
        </roms>
        """
        pack = parse_romraider_xml(xml)
        rdef = pack.by_id("SUB512")
        assert rdef is not None
        self.assertEqual(rdef.tables, ())
        self.assertEqual(
            rdef.xml_checksums,
            (
                XmlChecksumDef(
                    type="subarudbw",
                    extra=(("tableaddr", "0x7FB80"), ("count", "12")),
                ),
            ),
        )

        prov = Subaru32BitDensoChecksumProvider()
        self.assertTrue(prov.can_handle(rdef))
        img = _build_subaru_rom_image(
            0x80000,
            internal_id_addr=0x2000,
            internal_id=b"SUB512",
            table_addr=0x7FB80,
            regions=[(0x0000, 0x0FFF), (0x2000, 0x2FFF)],
        )
        recalc = prov.recalculate(bytes(img), rdef)
        rep = prov.verify(recalc, rdef)
        self.assertTrue(rep.valid)
        self.assertEqual(len(rep.domains), 2)

    def test_checksum_fix_guards_explicit_checksum_non_subaru_and_invalid_sizes(self) -> None:
        good_14 = _hex_zeros(14 * 12)
        bad_10 = _hex_zeros(10)

        # 1. Explicit <checksum> takes precedence while "Checksum Fix" stays excluded.
        xml_explicit = f"""
        <roms>
          <rom>
            <romid>
              <xmlid>EXPL01</xmlid>
              <internalidaddress>2000</internalidaddress>
              <internalidstring>EXPL01</internalidstring>
              <make>Subaru</make>
              <filesize>1024kb</filesize>
            </romid>
            <checksum type="subarudbw" tableaddr="0xFFBA0" count="10"/>
            <table type="Switch" name="Checksum Fix" storageaddress="0xFFB80">
              <state name="enabled" data="{good_14}"/>
            </table>
          </rom>
        </roms>
        """
        r_expl = parse_romraider_xml(xml_explicit).by_id("EXPL01")
        assert r_expl is not None
        self.assertEqual(r_expl.tables, ())
        self.assertEqual(len(r_expl.xml_checksums), 1)
        self.assertEqual(
            dict(r_expl.xml_checksums[0].extra),
            {"tableaddr": "0xFFBA0", "count": "10"},
        )

        # 2. Invalid byte_len (not divisible by 12), missing states, misaligned addr, OOB addr:
        #    none synthesize XmlChecksumDef, and all exclude "Checksum Fix" from tables.
        bad_cases = [
            (
                "BADLEN",
                "Subaru",
                "1024kb",
                "",
                "",
                "0xFFB80",
                f'<state name="enabled" data="{bad_10}"/>',
            ),
            ("NOSTATE", "Subaru", "1024kb", "", "", "0xFFB80", ""),
            (
                "UNALIGN",
                "Subaru",
                "1024kb",
                "",
                "",
                "0xFFB81",
                f'<state name="enabled" data="{good_14}"/>',
            ),
            (
                "OOB",
                "Subaru",
                "1024kb",
                "",
                "",
                "0xFFF80",
                f'<state name="enabled" data="{good_14}"/>',
            ),
            (
                "SIZE192K",
                "Subaru",
                "192kb",
                "",
                "",
                "0x2FB80",
                f'<state name="enabled" data="{good_14}"/>',
            ),
            (
                "SIZE2M",
                "Subaru",
                "2048kb",
                "",
                "",
                "0x1FFB80",
                f'<state name="enabled" data="{good_14}"/>',
            ),
            (
                "NONSUB",
                "Nissan",
                "1024kb",
                "",
                "",
                "0xFFB80",
                f'<state name="enabled" data="{good_14}"/>',
            ),
            (
                "UNATTR",
                "",
                "1024kb",
                "",
                "",
                "0xFFB80",
                f'<state name="enabled" data="{good_14}"/>',
            ),
            (
                "SUB16MOD",
                "Subaru",
                "1024kb",
                "subaru16",
                "",
                "0xFFB80",
                f'<state name="enabled" data="{good_14}"/>',
            ),
        ]
        for xmlid, make, fsize, csmod, fmeth, addr, state_xml in bad_cases:
            with self.subTest(xmlid=xmlid):
                xml = f"""
                <roms>
                  <rom>
                    <romid>
                      <xmlid>{xmlid}</xmlid>
                      <internalidaddress>2000</internalidaddress>
                      <internalidstring>{xmlid}</internalidstring>
                      {"<make>" + make + "</make>" if make else ""}
                      <filesize>{fsize}</filesize>
                      {"<checksummodule>" + csmod + "</checksummodule>" if csmod else ""}
                      {"<flashmethod>" + fmeth + "</flashmethod>" if fmeth else ""}
                    </romid>
                    <table type="Switch" name="Checksum Fix" storageaddress="{addr}">
                      {state_xml}
                    </table>
                  </rom>
                </roms>
                """
                rdef = parse_romraider_xml(xml).by_id(xmlid)
                assert rdef is not None
                self.assertEqual(rdef.tables, ())
                self.assertEqual(rdef.xml_checksums, ())

        # 3. Subaru identified via checksummodule, flashmethod (without <make>), or
        #    rebadged Saab 9-2X with flashmethod="subarucan" synthesizes.
        for xmlid, make, csmod, fmeth in (
            ("MODONLY", "", "subarudbw", ""),
            ("FMETHONLY", "", "", "subarucan"),
            ("SAAB92X", "Saab", "", "subarucan"),
        ):
            with self.subTest(xmlid=xmlid):
                xml = f"""
                <roms>
                  <rom>
                    <romid>
                      <xmlid>{xmlid}</xmlid>
                      <internalidaddress>2000</internalidaddress>
                      <internalidstring>{xmlid}</internalidstring>
                      {"<make>" + make + "</make>" if make else ""}
                      <filesize>1024kb</filesize>
                      {"<checksummodule>" + csmod + "</checksummodule>" if csmod else ""}
                      {"<flashmethod>" + fmeth + "</flashmethod>" if fmeth else ""}
                    </romid>
                    <table type="Switch" name="Checksum Fix" storageaddress="0xFFB80">
                      <state name="enabled" data="{good_14}"/>
                    </table>
                  </rom>
                </roms>
                """
                rdef = parse_romraider_xml(xml).by_id(xmlid)
                assert rdef is not None
                self.assertEqual(rdef.tables, ())
                self.assertEqual(
                    rdef.xml_checksums,
                    (
                        XmlChecksumDef(
                            type="subarudbw",
                            extra=(("tableaddr", "0xFFB80"), ("count", "14")),
                        ),
                    ),
                )

    def test_inherited_checksum_fix_state_length_override_and_malformed_states(self) -> None:
        state_14 = _hex_zeros(14 * 12)
        state_16 = _hex_zeros(16 * 12)
        xml = f"""
        <roms>
          <rom>
            <romid>
              <xmlid>32BITBASE</xmlid>
              <make>Subaru</make>
              <filesize>1024kb</filesize>
            </romid>
            <table type="Switch" name="Checksum Fix" category="Checksum Fix" sizey="1">
              <state name="enabled" data="{state_14}"/>
              <state name="disabled" data="{state_14}"/>
            </table>
            <table type="1D" name="Rev Limit" category="Fuel" storagetype="uint16">
              <scaling units="RPM" expression="x" to_byte="x" format="0"/>
            </table>
          </rom>
          <rom base="32BITBASE">
            <romid>
              <xmlid>CHILD14</xmlid>
              <internalidaddress>2000</internalidaddress>
              <internalidstring>CHILD14</internalidstring>
            </romid>
            <table name="Checksum Fix" storageaddress="0xFFB80"/>
            <table name="Rev Limit" storageaddress="0x3000"/>
          </rom>
          <rom base="32BITBASE">
            <romid>
              <xmlid>CHILD16</xmlid>
              <internalidaddress>2000</internalidaddress>
              <internalidstring>CHILD16</internalidstring>
            </romid>
            <table name="Checksum Fix" storageaddress="0xFFB80">
              <state name="enabled" data="{state_16}"/>
            </table>
            <table name="Rev Limit" storageaddress="0x3000"/>
          </rom>
          <rom base="32BITBASE">
            <romid>
              <xmlid>BADSTATE</xmlid>
              <internalidaddress>2000</internalidaddress>
              <internalidstring>BADSTATE</internalidstring>
            </romid>
            <table name="Checksum Fix" storageaddress="0xFFB80">
              <state name="enabled" data="{state_14}"/>
              <state name="disabled" data="{state_16}"/>
            </table>
            <table name="Rev Limit" storageaddress="0x3000"/>
          </rom>
          <rom base="32BITBASE">
            <romid>
              <xmlid>BADADDR</xmlid>
              <internalidaddress>2000</internalidaddress>
              <internalidstring>BADADDR</internalidstring>
            </romid>
            <table name="Checksum Fix" storageaddress="-0x10"/>
            <table name="Rev Limit" storageaddress="0x3000"/>
          </rom>
        </roms>
        """
        pack = parse_romraider_xml(xml)
        self.assertEqual(pack.rom_ids(), ("CHILD14", "CHILD16", "BADSTATE", "BADADDR"))

        c14 = pack.by_id("CHILD14")
        c16 = pack.by_id("CHILD16")
        bad_st = pack.by_id("BADSTATE")
        bad_addr = pack.by_id("BADADDR")
        assert c14 is not None and c16 is not None and bad_st is not None and bad_addr is not None

        self.assertIsNone(c14.table_by_name("Checksum Fix"))
        self.assertEqual(
            c14.xml_checksums,
            (XmlChecksumDef(type="subarudbw", extra=(("tableaddr", "0xFFB80"), ("count", "14"))),),
        )
        self.assertIsNone(c16.table_by_name("Checksum Fix"))
        self.assertIsNotNone(c16.table_by_name("Rev Limit"))
        self.assertEqual(
            c16.xml_checksums,
            (XmlChecksumDef(type="subarudbw", extra=(("tableaddr", "0xFFB80"), ("count", "16"))),),
        )

        # Malformed Checksum Fix fails closed without dropping the ROM or exposing the switch.
        for bad_rom in (bad_st, bad_addr):
            self.assertIsNone(bad_rom.table_by_name("Checksum Fix"))
            self.assertIsNotNone(bad_rom.table_by_name("Rev Limit"))
            self.assertEqual(bad_rom.xml_checksums, ())

    def test_checksum_offsets_protects_descriptor_table_range_and_handles_edge_cases(self) -> None:
        # 1. Exact descriptor table range 0xFFB80..0xFFC27 (14 * 12 = 168 bytes) on 1 MiB ROM.
        rdef_1m = RomDefinition(
            rom_id=RomIdDef("SUBOFF1", 0, "SUBOFF1", file_size=0x100000),
            checksum_layout=None,
            tables=(),
            xml_checksums=(
                XmlChecksumDef(
                    type="subarudbw",
                    extra=(("tableaddr", "0xFFB80"), ("count", "14")),
                ),
            ),
        )
        sess_1m = RomSession(
            rdef_1m, bytes(0x100000), checksum_registry=_subaru_checksum_registry()
        )
        offsets_1m = sess_1m.checksum_offsets()
        expected_1m = frozenset(range(0xFFB80, 0xFFC28))
        self.assertEqual(offsets_1m, expected_1m)
        self.assertNotIn(0xFFB7F, offsets_1m)
        self.assertNotIn(0xFFC28, offsets_1m)

        # 2. table_addr alias without count defaults to 32 entries clamped to image size,
        #    bare hex without 0x + hex count both work, and non-Subaru / unaligned /
        #    short-tail / malformed values are ignored safely.
        rdef_small = RomDefinition(
            rom_id=RomIdDef("SUBOFF2", 0, "SUBOFF2", file_size=0x200),
            checksum_layout=None,
            tables=(),
            xml_checksums=(
                XmlChecksumDef(type="subarudbw", sum_loc=0x10),
                XmlChecksumDef(
                    type="subarudbw",
                    extra=(("tableaddr", "40"), ("count", "0x02")),
                ),
                XmlChecksumDef(
                    type="subaru-32bit-denso",
                    extra=(("table_addr", "0x1E0"),),
                ),
                XmlChecksumDef(
                    type="subarudbw",
                    extra=(("tableaddr", "0x80"), ("count", "999999999")),
                ),
                XmlChecksumDef(
                    type="custom-crc",
                    extra=(("tableaddr", "0x20"), ("count", "2")),
                ),
                XmlChecksumDef(
                    type="subarudbw",
                    extra=(("tableaddr", "0x21"), ("count", "2")),
                ),
                XmlChecksumDef(
                    type="subarudbw",
                    extra=(("tableaddr", "0x1FC"), ("count", "1")),
                ),
                XmlChecksumDef(
                    type="subarudbw",
                    extra=(("tableaddr", "not-hex"), ("count", "4")),
                ),
                XmlChecksumDef(
                    type="subarudbw",
                    extra=(("tableaddr", "0x20"), ("count", "0")),
                ),
                XmlChecksumDef(
                    type="subarudbw",
                    extra=(("tableaddr", "0x20"), ("count", "abc")),
                ),
                XmlChecksumDef(
                    type="subarudbw",
                    extra=(("tableaddr", "-0x10"), ("count", "2")),
                ),
            ),
        )
        sess_small = RomSession(rdef_small, bytes(0x200))
        offsets_small = sess_small.checksum_offsets()
        expected_small = (
            set(range(0x10, 0x14))
            | set(range(0x40, 0x58))
            | set(range(0x1E0, 0x200))
            | set(range(0x80, 0x200))
        )
        self.assertEqual(offsets_small, expected_small)
        self.assertNotIn(0x20, offsets_small)
        self.assertNotIn(0x21, offsets_small)

        # 3. Empty cs.type with Subaru checksum_module protects descriptor range;
        #    empty cs.type without Subaru module does not.
        rdef_empty_type_sub = RomDefinition(
            rom_id=RomIdDef(
                "SUBEMPTY", 0, "SUBEMPTY", file_size=0x200, checksum_module="subarudbw"
            ),
            checksum_layout=None,
            tables=(),
            xml_checksums=(XmlChecksumDef(type="", extra=(("tableaddr", "0x60"), ("count", "2"))),),
        )
        self.assertEqual(
            RomSession(rdef_empty_type_sub, bytes(0x200)).checksum_offsets(),
            frozenset(range(0x60, 0x78)),
        )
        rdef_empty_type_other = RomDefinition(
            rom_id=RomIdDef("OTHEMP", 0, "OTHEMP", file_size=0x200, checksum_module="other"),
            checksum_layout=None,
            tables=(),
            xml_checksums=(XmlChecksumDef(type="", extra=(("tableaddr", "0x60"), ("count", "2"))),),
        )
        self.assertEqual(
            RomSession(rdef_empty_type_other, bytes(0x200)).checksum_offsets(),
            frozenset(),
        )

    def test_provider_retains_0xffba0_and_0x7fba0_fallbacks_without_checksum_fix(self) -> None:
        prov = Subaru32BitDensoChecksumProvider()
        reg = _subaru_checksum_registry()
        for fsize, fallback_addr, xmlid in (
            (0x100000, 0xFFBA0, "FALL1M"),
            (0x80000, 0x7FBA0, "FALL512K"),
        ):
            with self.subTest(xmlid=xmlid):
                xml = f"""
                <roms>
                  <rom>
                    <romid>
                      <xmlid>{xmlid}</xmlid>
                      <internalidaddress>2000</internalidaddress>
                      <internalidstring>{xmlid}</internalidstring>
                      <make>Subaru</make>
                      <filesize>{fsize}</filesize>
                      <checksummodule>subarudbw</checksummodule>
                    </romid>
                  </rom>
                </roms>
                """
                rdef = parse_romraider_xml(xml).by_id(xmlid)
                assert rdef is not None
                self.assertEqual(rdef.xml_checksums, ())
                self.assertTrue(prov.can_handle(rdef))

                # Fallback descriptor range is protected statically (even on zero buffer).
                zero_sess = RomSession(rdef, bytes(fsize), checksum_registry=reg)
                self.assertEqual(
                    zero_sess.checksum_offsets(),
                    frozenset(range(fallback_addr, fallback_addr + 24 * 12)),
                )

                img = _build_subaru_rom_image(
                    fsize,
                    internal_id_addr=0x2000,
                    internal_id=xmlid.encode("ascii"),
                    table_addr=fallback_addr,
                    regions=[(0x0000, 0x0FFF), (0x2000, 0x2FFF)],
                )
                fixed = prov.recalculate(bytes(img), rdef)
                report = prov.verify(fixed, rdef)
                self.assertTrue(report.valid)
                self.assertEqual(len(report.domains), 2)
                self.assertEqual(report.domains[0].field, fallback_addr + 8)
                self.assertEqual(report.domains[1].field, fallback_addr + 20)

        # Bare <checksum type="subarudbw" count="16"/> protects 16 fallback entries at 0xFFBA0.
        rdef_cnt = RomDefinition(
            rom_id=RomIdDef("FALLCNT", 0, "FALLCNT", file_size=0x100000),
            checksum_layout=None,
            tables=(),
            xml_checksums=(XmlChecksumDef(type="subarudbw", extra=(("count", "16"),)),),
        )
        sess_cnt = RomSession(rdef_cnt, bytes(0x100000), checksum_registry=reg)
        self.assertEqual(
            sess_cnt.checksum_offsets(),
            frozenset(range(0xFFBA0, 0xFFBA0 + 16 * 12)),
        )


if __name__ == "__main__":
    unittest.main()
