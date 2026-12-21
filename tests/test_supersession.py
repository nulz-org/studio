"""Unit tests for fail-closed ROM supersession (#286) and table deduplication (#287 A1)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from nulz.flashing import (
    FlashCapabilities,
    FlashEcuIdentity,
    FlashPolicy,
    FlashStateMachine,
    SimulatedFlashProvider,
    expected_confirmation_token,
)
from nulz.plugins.api import FlashResult
from nulz.rom import (
    ChecksumLayoutDef,
    DefinitionManager,
    DefinitionSourceEntry,
    RomDefinition,
    RomDefinitionPack,
    RomIdDef,
    RomSupersession,
    Runtime32DomainDef,
    StockPrefixDef,
    Sum16DomainDef,
    default_format_registry,
    load_definition_pack,
    load_json_definition_pack,
)
from nulz.rom.checksums import ChecksumRegistry, recalculate_checksums, verify_checksums
from nulz.rom.defs import parse_definition_pack_document


def _sample_table(table_id: str = "tbl_fuel", addr: int = 0x200) -> dict:
    return {
        "id": table_id,
        "type": "2D",
        "name": "Target Fuel",
        "category": "Fuel",
        "description": "Synthetic 2D table",
        "address": addr,
        "storage_type": "uint8",
        "endian": "big",
        "size_x": 4,
        "size_y": 1,
        "scaling": {
            "units": "raw",
            "expression": "x",
            "to_raw": "x",
            "format": "0",
        },
    }


def _rom_entry(
    xmlid: str,
    *,
    internal_id_address: int = 0x100,
    file_size: int = 0x400,
    tables: list[dict] | None = None,
    inherits_tables_from: str | None = None,
    checksum_layout: dict | None = None,
    live_tuning: dict | None = None,
) -> dict:
    entry: dict = {
        "rom_id": {
            "xmlid": xmlid,
            "internal_id_address": internal_id_address,
            "internal_id_string": xmlid,
            "ecu_id": xmlid,
            "make": "Generic",
            "model": "Bench",
            "file_size": file_size,
        }
    }
    if tables is not None:
        entry["tables"] = tables
    if inherits_tables_from is not None:
        entry["inherits_tables_from"] = inherits_tables_from
    if checksum_layout is not None:
        entry["checksum_layout"] = checksum_layout
    if live_tuning is not None:
        entry["live_tuning"] = live_tuning
    return entry


def _sample_supersession_dict(
    source: str = "ECU_V2",
    target: str = "ECU_V3",
    *,
    bl_sha256: str = "a" * 64,
    flash_size: int = 0x4000,
    splice_offset: int = 0x1000,
    bl_start: int = 0x0000,
    bl_end: int = 0x1000,
    required_key32: list[int] | None = None,
    requires_full_write: bool = True,
) -> dict:
    return {
        "source": source,
        "target": target,
        "kind": "factory-update",
        "mcu": "MCU-SIM",
        "flash_size": flash_size,
        "splice_offset": splice_offset,
        "bootloader_hash_start": bl_start,
        "bootloader_hash_end": bl_end,
        "required_key32": required_key32 if required_key32 is not None else [0x11223344],
        "allowed_bootloader_sha256": [bl_sha256],
        "requires_full_write": requires_full_write,
        "trim_scope": "Sedan 5AT",
        "tcm_pairing_note": "Verify TCM software revision matches target calibration.",
        "evidence": "bench-verified",
    }


class _LayoutChecksumProvider:
    provider_id = "test-layout-cs"
    display_name = "Test Layout Checksums"
    aliases = ("test-layout-cs",)

    def can_handle(self, definition: RomDefinition) -> bool:
        return definition.checksum_layout is not None

    def verify(self, image: bytes | bytearray, definition: RomDefinition):
        assert definition.checksum_layout is not None
        return verify_checksums(image, definition.checksum_layout)

    def recalculate(self, image: bytes | bytearray, definition: RomDefinition) -> bytes:
        assert definition.checksum_layout is not None
        return recalculate_checksums(image, definition.checksum_layout)


class _SupersessionSimProvider(SimulatedFlashProvider):
    """Simulator with configurable extra identity metadata, part prefixes, and write path tracking."""

    def __init__(
        self,
        initial_rom: bytes | bytearray,
        *,
        ecu_id: str,
        rom_id: str,
        key32_field: str = "key32",
        key32_value: str | None = "0x11223344",
        part_prefixes: tuple[str, ...] = (),
        block_size: int = 0x1000,
        protected_prefix_bytes: int = 0x1000,
    ) -> None:
        super().__init__(
            initial_rom,
            ecu_id=ecu_id,
            rom_id=rom_id,
            mcu="MCU-SIM",
            block_size=block_size,
            chunk_size=0x1000,
            write_hardware_qualified=True,
        )
        self._key32_field = key32_field
        self._key32_value = key32_value
        self._part_prefixes = part_prefixes
        self._protected_prefix_bytes = protected_prefix_bytes
        self.write_rom_calls = 0
        self.write_blocks_direct_calls = 0
        self.last_reference_image: bytes | None = None
        self.last_written_image: bytes | None = None

    def capabilities(self) -> FlashCapabilities:
        base = super().capabilities()
        return FlashCapabilities(
            supports_read=base.supports_read,
            supports_verify=base.supports_verify,
            supports_write=base.supports_write,
            supports_block_write=base.supports_block_write,
            supports_recovery=base.supports_recovery,
            write_hardware_qualified=base.write_hardware_qualified,
            read_only_default=base.read_only_default,
            supported_transports=base.supported_transports,
            expected_rom_sizes=base.expected_rom_sizes,
            block_size=base.block_size,
            protected_prefix_bytes=self._protected_prefix_bytes,
            ecu_part_prefixes=self._part_prefixes,
        )

    def identify_ecu(self, connection=None) -> FlashEcuIdentity:
        extra: dict[str, str] = {}
        if self._key32_value is not None:
            extra[self._key32_field] = self._key32_value
        return FlashEcuIdentity(
            ecu_id=self.ecu_id,
            rom_id=self.rom_id,
            mcu=self.mcu,
            rom_size=len(self._memory),
            protocol="simulated",
            battery_voltage=self.battery_voltage,
            in_bootloader=self.corrupted,
            extra=extra,
        )

    def write_blocks(self, connection, image, blocks, *, confirmed=False, on_progress=None) -> FlashResult:
        self.write_blocks_direct_calls += 1
        return super().write_blocks(
            connection, image, blocks, confirmed=confirmed, on_progress=on_progress
        )

    def write_rom(
        self,
        connection,
        image: bytes,
        *,
        confirmed: bool = False,
        on_progress=None,
        reference_image: bytes | None = None,
    ) -> FlashResult:
        self.write_rom_calls += 1
        self.last_reference_image = bytes(reference_image) if reference_image is not None else None
        self.last_written_image = bytes(image)
        total_blocks = max(1, (len(image) + self.block_size - 1) // self.block_size)
        return super().write_blocks(
            connection,
            image,
            range(total_blocks),
            confirmed=confirmed,
            on_progress=on_progress,
        )


def _build_checksummed_rom(
    *,
    rom_id: str,
    prefix_fill: int,
    body_fill: int,
    size: int = 0x4000,
    splice_offset: int = 0x1000,
    id_offset: int = 0x1100,
    writable_covers_prefix: bool = False,
) -> tuple[bytes, ChecksumLayoutDef, RomDefinition]:
    """Build a synthetic ROM image with low-ROM boot sum16 + writable sum16 & runtime32 domains."""
    buf = bytearray(size)
    for idx in range(splice_offset):
        buf[idx] = (prefix_fill + idx * 3) & 0xFF
    for idx in range(splice_offset, size):
        buf[idx] = (body_fill + idx * 5) & 0xFF
    encoded = rom_id.encode("latin-1")
    buf[id_offset : id_offset + len(encoded)] = encoded

    boot_sum16 = Sum16DomainDef(
        key="sum16_boot",
        field=0x0FFE,
        start=0x0000,
        end=0x1000,
        exclusions=frozenset({0x0FFE}),
    )
    main_start = 0x0000 if writable_covers_prefix else splice_offset
    cal_sum16 = Sum16DomainDef(
        key="sum16_cal",
        field=0x3FF0,
        start=main_start,
        end=0x3FF2,
        exclusions=frozenset({0x3FF0}),
    )
    rt32 = Runtime32DomainDef(
        key="runtime32_main",
        sum_field=0x3FF8,
        xor_field=0x3FFC,
        start=main_start,
        end=0x4000,
        exclusions=frozenset({0x3FF8, 0x3FFC}),
    )
    # Compute boot sum16 inside prefix first so prefix hash is stable.
    raw_layout = ChecksumLayoutDef(
        key=f"{rom_id}_layout",
        rom_size=size,
        recalculation_order=("sum16_boot", "sum16_cal", "runtime32_main"),
        sum16_domains=(boot_sum16, cal_sum16),
        runtime32_domains=(rt32,),
        build_stock_prefix=None,
    )
    img = recalculate_checksums(bytes(buf), raw_layout)
    prefix_sha = hashlib.sha256(img[:splice_offset]).hexdigest()
    layout_with_prefix = ChecksumLayoutDef(
        key=f"{rom_id}_layout",
        rom_size=size,
        recalculation_order=("sum16_boot", "sum16_cal", "runtime32_main"),
        sum16_domains=(boot_sum16, cal_sum16),
        runtime32_domains=(rt32,),
        build_stock_prefix=StockPrefixDef(
            end=splice_offset,
            sha256=prefix_sha,
            retained_sum16="sum16_boot",
        ),
    )
    rom_def = RomDefinition(
        rom_id=RomIdDef(
            xmlid=rom_id,
            ecu_id=rom_id,
            internal_id_address=id_offset,
            internal_id_string=rom_id,
            file_size=size,
        ),
        checksum_layout=layout_with_prefix,
        tables=(),
    )
    return img, layout_with_prefix, rom_def


class TableInheritanceAndSplitPackTests(unittest.TestCase):
    """Tests for inherits_tables_from, multi-file *.romdef.json packs, and RomSupersession."""

    def test_inherits_tables_from_single_file_preserves_sibling_metadata(self) -> None:
        base_lt = {"protocol": "test-lt", "protocol_meta": {"pool_size": 256, "max_slots": 4}}
        sib_lt = {"protocol": "test-lt", "protocol_meta": {"pool_size": 512, "max_slots": 8}}
        doc = {
            "schema_version": 1,
            "roms": [
                _rom_entry(
                    "CAL_BASE",
                    tables=[_sample_table("t1", 0x200), _sample_table("t2", 0x240)],
                    live_tuning=base_lt,
                ),
                _rom_entry(
                    "CAL_SIB",
                    inherits_tables_from="CAL_BASE",
                    live_tuning=sib_lt,
                ),
            ],
        }
        pack = parse_definition_pack_document(doc, source_path=Path("single.json"))
        base = pack.by_id("CAL_BASE")
        sib = pack.by_id("CAL_SIB")
        assert base is not None and sib is not None
        self.assertEqual(sib.tables, base.tables)
        self.assertEqual(len(sib.tables), 2)
        self.assertEqual(sib.rom_id.xmlid, "CAL_SIB")
        self.assertEqual(sib.rom_id.internal_id_string, "CAL_SIB")
        assert sib.live_tuning is not None
        self.assertEqual(sib.live_tuning.protocol_meta["pool_size"], 512)
        self.assertEqual(sib.source_path, Path("single.json"))

    def test_inherits_tables_from_rejections(self) -> None:
        # Missing base
        with self.assertRaisesRegex(ValueError, "unknown base"):
            parse_definition_pack_document(
                {
                    "schema_version": 1,
                    "roms": [_rom_entry("SIB", inherits_tables_from="MISSING")],
                }
            )
        # Self-inheritance
        with self.assertRaisesRegex(ValueError, "from itself"):
            parse_definition_pack_document(
                {
                    "schema_version": 1,
                    "roms": [_rom_entry("SELF", inherits_tables_from="SELF")],
                }
            )
        # Cycle A <-> B
        with self.assertRaisesRegex(ValueError, "cycles|multi-hop"):
            parse_definition_pack_document(
                {
                    "schema_version": 1,
                    "roms": [
                        _rom_entry("ROM_A", inherits_tables_from="ROM_B"),
                        _rom_entry("ROM_B", inherits_tables_from="ROM_A"),
                    ],
                }
            )
        # Multi-hop chain A -> B -> C
        with self.assertRaisesRegex(ValueError, "cycles|multi-hop"):
            parse_definition_pack_document(
                {
                    "schema_version": 1,
                    "roms": [
                        _rom_entry("ROM_C", tables=[_sample_table()]),
                        _rom_entry("ROM_B", inherits_tables_from="ROM_C"),
                        _rom_entry("ROM_A", inherits_tables_from="ROM_B"),
                    ],
                }
            )
        # Conflicting non-empty tables + inherits_tables_from
        with self.assertRaisesRegex(ValueError, "both 'inherits_tables_from'.*non-empty 'tables'"):
            parse_definition_pack_document(
                {
                    "schema_version": 1,
                    "roms": [
                        _rom_entry("BASE", tables=[_sample_table("t1", 0x200)]),
                        _rom_entry(
                            "SIB",
                            tables=[_sample_table("t2", 0x220)],
                            inherits_tables_from="BASE",
                        ),
                    ],
                }
            )

    def test_cross_file_split_directory_and_zip_pack_with_supersessions(self) -> None:
        sup_entry = _sample_supersession_dict("ECU_V2", "ECU_V3")
        with tempfile.TemporaryDirectory() as td:
            pack_dir = Path(td) / "split_pack"
            pack_dir.mkdir()
            # Intentionally name sibling file alphabetically BEFORE base file.
            (pack_dir / "01_sibling.romdef.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "roms": [_rom_entry("ECU_V3", inherits_tables_from="ECU_V2")],
                    }
                ),
                encoding="utf-8",
            )
            (pack_dir / "02_base.romdef.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "roms": [_rom_entry("ECU_V2", tables=[_sample_table()])],
                    }
                ),
                encoding="utf-8",
            )
            (pack_dir / "03_supersessions.romdef.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "supersessions": [sup_entry],
                    }
                ),
                encoding="utf-8",
            )

            dir_pack = load_json_definition_pack(pack_dir)
            v2 = dir_pack.by_id("ECU_V2")
            v3 = dir_pack.by_id("ECU_V3")
            assert v2 is not None and v3 is not None
            self.assertEqual(v3.tables, v2.tables)
            self.assertEqual(v3.source_path, pack_dir / "01_sibling.romdef.json")
            self.assertEqual(v2.source_path, pack_dir / "02_base.romdef.json")
            found = dir_pack.find_supersession("ECU_V2", "ECU_V3")
            assert found is not None
            self.assertEqual(found.source, "ECU_V2")
            self.assertEqual(found.target, "ECU_V3")
            self.assertEqual(found.trim_scope, "Sedan 5AT")

            # Also verify via load_definition_pack / RomFormatRegistry.load_mixed
            mixed_dir_pack = load_definition_pack(pack_dir)
            self.assertIsNotNone(mixed_dir_pack.find_supersession("ECU_V2", "ECU_V3"))

            # Build equivalent .zip archive and load via both loaders and NativeJsonProvider
            zip_path = Path(td) / "split_pack.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                for p in sorted(pack_dir.glob("*.romdef.json")):
                    zf.write(p, arcname=f"nested/{p.name}")

            zip_pack = load_json_definition_pack(zip_path)
            zv2 = zip_pack.by_id("ECU_V2")
            zv3 = zip_pack.by_id("ECU_V3")
            assert zv2 is not None and zv3 is not None
            self.assertEqual(zv3.tables, zv2.tables)
            self.assertEqual(zv3.source_path, zip_path)
            self.assertIsNotNone(zip_pack.find_supersession("PART-ECU_V2", "ECU_V3", part_prefixes=("PART-",)))

            prov = default_format_registry().provider_for(zip_path)
            assert prov is not None
            prov_pack = prov.load(zip_path)
            self.assertIn("ECU_V2", prov_pack.supersessions)
            self.assertIsNotNone(load_definition_pack(zip_path).find_supersession("ECU_V2", "ECU_V3"))

    def test_supersession_validation_and_multihop_rejections(self) -> None:
        # Empty source / target
        with self.assertRaises(ValueError):
            RomSupersession(source="", target="ECU_V3")
        with self.assertRaises(ValueError):
            RomSupersession(source="ECU_V2", target="  ")
        # Source == Target
        with self.assertRaises(ValueError):
            RomSupersession(source="ecu_v2", target="ECU_V2")
        # Non-hex / short SHA-256
        with self.assertRaises(ValueError):
            RomSupersession(
                source="ECU_V2",
                target="ECU_V3",
                flash_size=0x4000,
                bootloader_hash_start=0,
                bootloader_hash_end=0x1000,
                allowed_bootloader_sha256=("z" * 64,),
            )
        with self.assertRaises(ValueError):
            RomSupersession(
                source="ECU_V2",
                target="ECU_V3",
                flash_size=0x4000,
                bootloader_hash_start=0,
                bootloader_hash_end=0x1000,
                allowed_bootloader_sha256=("abcd",),
            )
        # Negative offsets
        with self.assertRaises(ValueError):
            RomSupersession(source="ECU_V2", target="ECU_V3", splice_offset=-1)
        # Invalid bootloader_hash_end <= start when hashes declared
        with self.assertRaises(ValueError):
            RomSupersession(
                source="ECU_V2",
                target="ECU_V3",
                flash_size=0x4000,
                bootloader_hash_start=0x1000,
                bootloader_hash_end=0x1000,
                allowed_bootloader_sha256=("a" * 64,),
            )
        # Out-of-range bootloader_hash_end > flash_size
        with self.assertRaises(ValueError):
            RomSupersession(
                source="ECU_V2",
                target="ECU_V3",
                flash_size=0x1000,
                bootloader_hash_start=0,
                bootloader_hash_end=0x2000,
                allowed_bootloader_sha256=("a" * 64,),
            )
        # Multi-hop chain A->B and B->C inside a pack
        with self.assertRaisesRegex(ValueError, "multi-hop"):
            parse_definition_pack_document(
                {
                    "schema_version": 1,
                    "supersessions": [
                        _sample_supersession_dict("ECU_V1", "ECU_V2"),
                        _sample_supersession_dict("ECU_V2", "ECU_V3"),
                    ],
                }
            )
        # Conflicting duplicates in same pack rejected; identical duplicates allowed
        identical_pack = parse_definition_pack_document(
            {
                "schema_version": 1,
                "supersessions": [
                    _sample_supersession_dict("ECU_V2", "ECU_V3"),
                    _sample_supersession_dict("ecu_v2", "ecu_v3"),
                ],
            }
        )
        self.assertIn("ECU_V2", identical_pack.supersessions)
        with self.assertRaisesRegex(ValueError, "conflicting duplicate"):
            parse_definition_pack_document(
                {
                    "schema_version": 1,
                    "supersessions": [
                        _sample_supersession_dict("ECU_V2", "ECU_V3", bl_sha256="a" * 64),
                        _sample_supersession_dict("ECU_V2", "ECU_V3", bl_sha256="b" * 64),
                    ],
                }
            )

    def test_definition_manager_merges_and_rejects_conflicting_supersessions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            roms_file = root / "roms.romdef.json"
            sup_a = root / "sup_a.romdef.json"
            sup_a_dup = root / "sup_a_dup.romdef.json"
            sup_conflict = root / "sup_conflict.romdef.json"
            sup_chain = root / "sup_chain.romdef.json"

            roms_file.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "roms": [
                            _rom_entry("ECU_V2", tables=[_sample_table()]),
                            _rom_entry("ECU_V3", inherits_tables_from="ECU_V2"),
                        ],
                    }
                ),
                encoding="utf-8",
            )
            sup_a.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "supersessions": [_sample_supersession_dict("ECU_V2", "ECU_V3", bl_sha256="a" * 64)],
                    }
                ),
                encoding="utf-8",
            )
            sup_a_dup.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "supersessions": [_sample_supersession_dict("ECU_V2", "ECU_V3", bl_sha256="a" * 64)],
                    }
                ),
                encoding="utf-8",
            )
            sup_conflict.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "supersessions": [_sample_supersession_dict("ECU_V2", "ECU_V3", bl_sha256="b" * 64)],
                    }
                ),
                encoding="utf-8",
            )
            sup_chain.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "supersessions": [_sample_supersession_dict("ECU_V3", "ECU_V4", bl_sha256="c" * 64)],
                    }
                ),
                encoding="utf-8",
            )

            # Identical duplicate merges cleanly
            mgr_ok = DefinitionManager(
                [
                    DefinitionSourceEntry(str(roms_file), enabled=True),
                    DefinitionSourceEntry(str(sup_a), enabled=True),
                    DefinitionSourceEntry(str(sup_a_dup), enabled=True),
                ]
            )
            pack_ok, statuses_ok = mgr_ok.load_all()
            self.assertTrue(all(st.loaded for st in statuses_ok))
            self.assertIn("ECU_V2", pack_ok.supersessions)
            self.assertIsNotNone(mgr_ok.resolve_supersession("ECU_V2", "ECU_V3"))

            # Conflicting duplicate across enabled sources fails closed
            mgr_bad = DefinitionManager(
                [
                    DefinitionSourceEntry(str(roms_file), enabled=True),
                    DefinitionSourceEntry(str(sup_a), enabled=True),
                    DefinitionSourceEntry(str(sup_conflict), enabled=True),
                ]
            )
            pack_bad, statuses_bad = mgr_bad.load_all()
            self.assertFalse(statuses_bad[2].loaded)
            self.assertIn("conflicting", statuses_bad[2].error.lower())
            self.assertIsNone(mgr_bad.resolve_supersession("ECU_V2", "ECU_V3"))
            self.assertNotIn("ECU_V2", pack_bad.supersessions)

            # Multi-hop chain across enabled sources fails closed
            mgr_chain = DefinitionManager(
                [
                    DefinitionSourceEntry(str(sup_a), enabled=True),
                    DefinitionSourceEntry(str(sup_chain), enabled=True),
                ]
            )
            pack_chain, statuses_chain = mgr_chain.load_all()
            self.assertFalse(statuses_chain[1].loaded)
            self.assertIn("multi-hop", statuses_chain[1].error.lower())
            self.assertEqual(len(pack_chain.supersessions), 0)

            # Disabled conflicting source does not interfere
            mgr_dis = DefinitionManager(
                [
                    DefinitionSourceEntry(str(sup_a), enabled=True),
                    DefinitionSourceEntry(str(sup_conflict), enabled=False),
                ]
            )
            pack_dis, statuses_dis = mgr_dis.load_all()
            self.assertTrue(statuses_dis[0].loaded)
            self.assertFalse(statuses_dis[1].loaded)
            self.assertIn("ECU_V2", pack_dis.supersessions)

    def test_supersession_hardening_invariants_sentinels_ambiguity_and_duplicates(self) -> None:
        # 1. Sentinel values rejected: empty normalized token, 0x0/0xFFFFFFFF key32, all-0/all-f SHA-256
        with self.assertRaisesRegex(ValueError, "alphanumeric"):
            RomSupersession(source="---", target="ECU_V3")
        with self.assertRaisesRegex(ValueError, "alphanumeric"):
            RomSupersession(source="ECU_V2", target="___")
        for sentinel_key in (0x00000000, 0xFFFFFFFF):
            with self.assertRaisesRegex(ValueError, "sentinel"):
                RomSupersession(
                    source="ECU_V2",
                    target="ECU_V3",
                    required_key32=(sentinel_key,),
                )
        for sentinel_sha in ("0" * 64, "f" * 64):
            with self.assertRaisesRegex(ValueError, "sentinel"):
                RomSupersession(
                    source="ECU_V2",
                    target="ECU_V3",
                    flash_size=0x4000,
                    splice_offset=0x1000,
                    bootloader_hash_start=0x0000,
                    bootloader_hash_end=0x1000,
                    allowed_bootloader_sha256=(sentinel_sha,),
                )

        # 2. bootloader_hash_end > splice_offset rejected in RomSupersession
        with self.assertRaisesRegex(ValueError, "exceeds splice_offset"):
            RomSupersession(
                source="ECU_V2",
                target="ECU_V3",
                flash_size=0x4000,
                splice_offset=0x0800,
                bootloader_hash_start=0x0000,
                bootloader_hash_end=0x1000,
                allowed_bootloader_sha256=("a" * 64,),
            )

        # 3. JSON null in optional string fields normalizes to "" (not "None"); non-strings rejected
        sup_null_doc = _sample_supersession_dict("ECU_V2", "ECU_V3")
        sup_null_doc["mcu"] = None
        sup_null_doc["trim_scope"] = None
        sup_null_doc["tcm_pairing_note"] = None
        sup_null_doc["evidence"] = None
        sup_null_doc["kind"] = None
        pack_null = parse_definition_pack_document(
            {"schema_version": 1, "supersessions": [sup_null_doc]}
        )
        parsed = pack_null.supersessions["ECU_V2"]
        self.assertEqual(parsed.kind, "factory-update")
        self.assertEqual(parsed.mcu, "")
        self.assertEqual(parsed.trim_scope, "")
        self.assertEqual(parsed.tcm_pairing_note, "")
        self.assertEqual(parsed.evidence, "")

        sup_bad_str = _sample_supersession_dict("ECU_V2", "ECU_V3")
        sup_bad_str["trim_scope"] = 12345
        with self.assertRaisesRegex(ValueError, "must be a string or null"):
            parse_definition_pack_document(
                {"schema_version": 1, "supersessions": [sup_bad_str]}
            )

        # 4. find_supersession rejects ambiguous part_prefixes match even when one matches directly
        sup_short = RomSupersession(source="CAL01A", target="CAL02A")
        sup_prefixed = RomSupersession(source="PARTCAL01A", target="CAL02A")
        pack_ambig = RomDefinitionPack(
            schema_version=1,
            source_path=None,
            roms=(),
            supersessions={"CAL01A": sup_short, "PARTCAL01A": sup_prefixed},
        )
        self.assertIsNone(
            pack_ambig.find_supersession("CAL01A", "CAL02A", part_prefixes=("PART",))
        )

        # 5. Duplicate normalized xmlid rejected in single pack / split dir
        with self.assertRaisesRegex(ValueError, "duplicate ROM xmlid"):
            parse_definition_pack_document(
                {
                    "schema_version": 1,
                    "roms": [
                        _rom_entry("CAL_DUP", tables=[_sample_table("t1", 0x200)]),
                        _rom_entry("cal_dup", tables=[_sample_table("t2", 0x220)]),
                    ],
                }
            )

        # 6. DefinitionManager targeted conflict poisoning leaves unrelated sources intact
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f0 = root / "s0.romdef.json"
            f1 = root / "s1.romdef.json"
            f2 = root / "s2.romdef.json"
            f0.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "supersessions": [
                            _sample_supersession_dict("ECU_A1", "ECU_A2", bl_sha256="a" * 64),
                            _sample_supersession_dict("ECU_M1", "ECU_M2", bl_sha256="c" * 64),
                        ],
                    }
                ),
                encoding="utf-8",
            )
            # f1 conflicts on ECU_A1 AND also mentions unrelated ECU_X1 -> ECU_X2
            f1.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "supersessions": [
                            _sample_supersession_dict("ECU_A1", "ECU_A2", bl_sha256="b" * 64),
                            _sample_supersession_dict("ECU_X1", "ECU_X2", bl_sha256="d" * 64),
                        ],
                    }
                ),
                encoding="utf-8",
            )
            f2.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "supersessions": [
                            _sample_supersession_dict("ECU_X1", "ECU_X2", bl_sha256="d" * 64),
                        ],
                    }
                ),
                encoding="utf-8",
            )
            mgr = DefinitionManager(
                [
                    DefinitionSourceEntry(str(f0), enabled=True),
                    DefinitionSourceEntry(str(f1), enabled=True),
                    DefinitionSourceEntry(str(f2), enabled=True),
                ]
            )
            pack, statuses = mgr.load_all()
            self.assertTrue(statuses[0].loaded)
            self.assertFalse(statuses[1].loaded)
            self.assertTrue(statuses[2].loaded)
            self.assertNotIn("ECU_A1", pack.supersessions)
            self.assertIn("ECU_M1", pack.supersessions)
            self.assertIn("ECU_X1", pack.supersessions)

        # 7. expected_confirmation_token rejects malformed supersession_pair
        with self.assertRaises(ValueError):
            expected_confirmation_token("ECU_V2", "a" * 64, supersession_pair="ECU_V2_NO_ARROW")
        with self.assertRaises(ValueError):
            expected_confirmation_token("ECU_V2", "a" * 64, supersession_pair=("ECU_V2", ""))
        with self.assertRaises(ValueError):
            expected_confirmation_token("ECU_V2", "a" * 64, supersession_pair=123)  # type: ignore[arg-type]


class FlashSupersessionStateMachineTests(unittest.TestCase):
    """Tests for two-stage fail-closed ROM supersession in FlashStateMachine."""

    def setUp(self) -> None:
        self.v2_img, self.v2_layout, self.v2_def = _build_checksummed_rom(
            rom_id="ECU_V2", prefix_fill=0x11, body_fill=0x22
        )
        self.v3_img, self.v3_layout, self.v3_def = _build_checksummed_rom(
            rom_id="ECU_V3", prefix_fill=0x99, body_fill=0x55
        )
        self.v2_bl_sha = hashlib.sha256(self.v2_img[:0x1000]).hexdigest().lower()
        self.sup_entry = RomSupersession(
            source="ECU_V2",
            target="ECU_V3",
            kind="factory-update",
            mcu="MCU-SIM",
            flash_size=len(self.v3_img),
            splice_offset=0x1000,
            bootloader_hash_start=0x0000,
            bootloader_hash_end=0x1000,
            required_key32=(0x11223344,),
            allowed_bootloader_sha256=(self.v2_bl_sha,),
            requires_full_write=True,
            trim_scope="Sedan 5AT",
            tcm_pairing_note="Requires matching TCM calibration.",
            evidence="bench-verified",
        )
        self.supersessions = {self.sup_entry.source: self.sup_entry}
        self.cs_registry = ChecksumRegistry((_LayoutChecksumProvider(),))
        self.fsm = FlashStateMachine(checksum_registry=self.cs_registry)

    def _sim(self, **kwargs) -> _SupersessionSimProvider:
        defaults = dict(
            ecu_id="PART-ECU_V2",
            rom_id="PART-ECU_V2",
            part_prefixes=("PART-",),
            key32_field="key32",
            key32_value="0x11223344",
        )
        defaults.update(kwargs)
        return _SupersessionSimProvider(self.v2_img, **defaults)

    def test_stage_a_fail_closed_defaults_and_gates(self) -> None:
        sim = self._sim()
        v3_sha = hashlib.sha256(self.v3_img).hexdigest()

        with tempfile.TemporaryDirectory() as bdir:
            # 1. Fail-closed default: allow_declared_supersession=False rejects even with supersessions map
            pol_default = FlashPolicy(
                read_only=False,
                dry_run=False,
                backup_dir=Path(bdir),
            )
            pf_default = self.fsm.preflight_write(
                sim,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol_default,
                confirmed=True,
                confirm_token=expected_confirmation_token("ECU_V2", v3_sha),
                supersessions=self.supersessions,
                write_mode="full",
            )
            self.assertFalse(pf_default.passed)
            self.assertIsNone(pf_default.supersession)
            id_chk = next(c for c in pf_default.checks if c.code == "rom_id_match")
            self.assertFalse(id_chk.passed)
            self.assertIn("allow_declared_supersession is disabled", id_chk.detail)

            # 2. Block write mode rejected when requires_full_write=True
            pol_sup = FlashPolicy(
                read_only=False,
                dry_run=False,
                allow_declared_supersession=True,
                require_readback_backup=True,
                backup_dir=Path(bdir),
            )
            sup_token = expected_confirmation_token(
                "PART-ECU_V2",
                v3_sha,
                supersession_pair=("ECU_V2", "ECU_V3"),
            )
            pf_block = self.fsm.preflight_write(
                sim,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol_sup,
                confirmed=True,
                confirm_token=sup_token,
                supersessions=self.supersessions,
                write_mode="block",
            )
            self.assertFalse(pf_block.passed)
            self.assertIsNone(pf_block.supersession)
            sup_chk_blk = next(c for c in pf_block.checks if c.code == "rom_supersession")
            self.assertFalse(sup_chk_blk.passed)
            self.assertIn("write_mode='full'", sup_chk_blk.detail)

            # 3. Disabled readback backup rejected
            pol_nobkp = FlashPolicy(
                read_only=False,
                dry_run=False,
                allow_declared_supersession=True,
                require_readback_backup=False,
                backup_dir=Path(bdir),
            )
            pf_nobkp = self.fsm.preflight_write(
                sim,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol_nobkp,
                confirmed=True,
                confirm_token=sup_token,
                supersessions=self.supersessions,
                write_mode="full",
            )
            self.assertFalse(pf_nobkp.passed)
            sup_chk_nb = next(c for c in pf_nobkp.checks if c.code == "rom_supersession")
            self.assertIn("require_readback_backup=True", sup_chk_nb.detail)

            # 4. Missing or mismatched key32 rejected; key32_5fe0 accepted
            sim_nokey = self._sim(key32_value=None)
            pf_nokey = self.fsm.preflight_write(
                sim_nokey,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol_sup,
                confirmed=True,
                confirm_token=sup_token,
                supersessions=self.supersessions,
                write_mode="full",
            )
            self.assertFalse(pf_nokey.passed)
            self.assertIn("key32", next(c for c in pf_nokey.checks if c.code == "rom_supersession").detail)

            sim_badkey = self._sim(key32_value="0xDEADBEEF")
            pf_badkey = self.fsm.preflight_write(
                sim_badkey,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol_sup,
                confirmed=True,
                confirm_token=sup_token,
                supersessions=self.supersessions,
                write_mode="full",
            )
            self.assertFalse(pf_badkey.passed)
            self.assertIn("0xDEADBEEF", next(c for c in pf_badkey.checks if c.code == "rom_supersession").detail)

            sim_altkey = self._sim(key32_field="key32_5fe0", key32_value="0x11223344")
            # 5. Same-ID confirmation token MUST NOT authorize supersession
            same_id_token = expected_confirmation_token("PART-ECU_V2", v3_sha)
            self.assertNotEqual(same_id_token, sup_token)
            self.assertIn("ECU_V2->ECU_V3", sup_token)
            pf_badtok = self.fsm.preflight_write(
                sim_altkey,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol_sup,
                confirmed=True,
                confirm_token=same_id_token,
                supersessions=self.supersessions,
                write_mode="full",
            )
            self.assertFalse(pf_badtok.passed)
            self.assertEqual(pf_badtok.expected_token, sup_token)
            self.assertFalse(next(c for c in pf_badtok.checks if c.code == "operator_confirmation").passed)

            # 6. Full valid Stage A preflight passes with supersession details
            pf_ok = self.fsm.preflight_write(
                sim_altkey,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol_sup,
                confirmed=True,
                confirm_token=sup_token,
                supersessions=self.supersessions,
                write_mode="full",
            )
            self.assertTrue(pf_ok.passed, pf_ok.blocking_failures)
            self.assertEqual(pf_ok.supersession, self.sup_entry)
            sup_chk_ok = next(c for c in pf_ok.checks if c.code == "rom_supersession")
            self.assertTrue(sup_chk_ok.passed)
            self.assertIn("ECU_V2 -> ECU_V3", sup_chk_ok.detail)
            self.assertIn("Sedan 5AT", sup_chk_ok.detail)
            self.assertIn("Requires matching TCM calibration.", sup_chk_ok.detail)

            # 7. Recovery operation never permits supersession
            pf_rec = self.fsm.preflight_write(
                sim,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol_sup,
                confirmed=True,
                confirm_token=expected_confirmation_token(
                    "PART-ECU_V2", v3_sha, operation="recovery", supersession_pair=("ECU_V2", "ECU_V3")
                ),
                operation="recovery",
                supersessions=self.supersessions,
                write_mode="full",
            )
            self.assertFalse(pf_rec.passed)
            self.assertIsNone(pf_rec.supersession)

    def test_stage_b_aborts_before_erase_on_bootloader_sha256_mismatch(self) -> None:
        # Same ECU ID and same key32, but different bootloader bytes inside [0..0x1000)
        rogue_v2 = bytearray(self.v2_img)
        rogue_v2[0x120] ^= 0xFF
        sim = _SupersessionSimProvider(
            bytes(rogue_v2),
            ecu_id="ECU_V2",
            rom_id="ECU_V2",
            key32_value="0x11223344",
        )
        v3_sha = hashlib.sha256(self.v3_img).hexdigest()
        sup_token = expected_confirmation_token(
            "ECU_V2", v3_sha, supersession_pair=("ECU_V2", "ECU_V3")
        )
        with tempfile.TemporaryDirectory() as bdir:
            pol = FlashPolicy(
                read_only=False,
                dry_run=False,
                allow_declared_supersession=True,
                require_readback_backup=True,
                backup_dir=Path(bdir),
            )
            outcome = self.fsm.write_rom(
                sim,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol,
                confirmed=True,
                confirm_token=sup_token,
                mode="full",
                supersessions=self.supersessions,
            )
            self.assertFalse(outcome.ok)
            self.assertEqual(outcome.state, "error")
            self.assertFalse(outcome.ecu_corrupted_possible)
            self.assertEqual(outcome.blocks_written, ())
            self.assertIn("bootloader SHA-256", outcome.error)
            # Backup was persisted, and ZERO write/erase calls reached provider
            self.assertIsNotNone(outcome.backup_path)
            assert outcome.backup_path is not None
            self.assertTrue(outcome.backup_path.is_file())
            self.assertEqual(sim.write_rom_calls, 0)
            self.assertEqual(sim.write_blocks_direct_calls, 0)
            self.assertEqual(sim.write_calls, 0)
            self.assertEqual(sim.rom_bytes, bytes(rogue_v2))

    def test_stage_b_in_memory_splice_and_full_v2_to_v3_write_success(self) -> None:
        sim = self._sim()
        v3_sha = hashlib.sha256(self.v3_img).hexdigest()
        sup_token = expected_confirmation_token(
            "PART-ECU_V2", v3_sha, supersession_pair=("ECU_V2", "ECU_V3")
        )
        # Ensure target V3 image has a different prefix from ECU V2 before flashing
        self.assertNotEqual(self.v3_img[:0x1000], self.v2_img[:0x1000])
        expected_spliced = self.v2_img[:0x1000] + self.v3_img[0x1000:]

        with tempfile.TemporaryDirectory() as bdir:
            pol = FlashPolicy(
                read_only=False,
                dry_run=False,
                allow_declared_supersession=True,
                require_readback_backup=True,
                verify_after_write=True,
                backup_dir=Path(bdir),
            )
            outcome = self.fsm.write_rom(
                sim,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol,
                confirmed=True,
                confirm_token=sup_token,
                mode="full",
                supersessions=self.supersessions,
            )
            self.assertTrue(outcome.ok, outcome.error)
            self.assertEqual(outcome.state, "complete")
            self.assertFalse(outcome.ecu_corrupted_possible)
            self.assertEqual(sim.write_rom_calls, 1)
            self.assertEqual(sim.write_blocks_direct_calls, 0)
            self.assertEqual(sim.last_reference_image, self.v2_img)
            self.assertEqual(sim.last_written_image, expected_spliced)
            self.assertEqual(sim.rom_bytes, expected_spliced)
            self.assertEqual(outcome.sha256, hashlib.sha256(expected_spliced).hexdigest())
            self.assertIn("spliced ECU prefix", outcome.detail)
            self.assertIsNotNone(outcome.backup_path)
            assert outcome.backup_path is not None
            self.assertEqual(outcome.backup_path.read_bytes(), self.v2_img)

    def test_stage_b_pre_spliced_offline_image_passthrough(self) -> None:
        sim = self._sim()
        # Pre-spliced offline image: V2 bootloader prefix + V3 body
        pre_spliced = self.v2_img[:0x1000] + self.v3_img[0x1000:]
        pre_sha = hashlib.sha256(pre_spliced).hexdigest()
        sup_token = expected_confirmation_token(
            "PART-ECU_V2", pre_sha, supersession_pair=("ECU_V2", "ECU_V3")
        )
        with tempfile.TemporaryDirectory() as bdir:
            pol = FlashPolicy(
                read_only=False,
                dry_run=False,
                allow_declared_supersession=True,
                require_readback_backup=True,
                verify_after_write=True,
                backup_dir=Path(bdir),
            )
            outcome = self.fsm.write_rom(
                sim,
                None,
                pre_spliced,
                rom_definition=self.v3_def,
                policy=pol,
                confirmed=True,
                confirm_token=sup_token,
                mode="full",
                supersessions=self.supersessions,
            )
            self.assertTrue(outcome.ok, outcome.error)
            self.assertEqual(sim.write_rom_calls, 1)
            self.assertEqual(sim.write_blocks_direct_calls, 0)
            self.assertEqual(sim.rom_bytes, pre_spliced)
            self.assertIn("pre-spliced prefix", outcome.detail)

    def test_stage_b_aborts_before_erase_if_post_splice_checksum_breaks(self) -> None:
        # Target writable checksum domain covers [0x0000..end), so replacing [0..0x1000) invalidates it.
        v3_coupled_img, _lay, v3_coupled_def = _build_checksummed_rom(
            rom_id="ECU_V3",
            prefix_fill=0x99,
            body_fill=0x55,
            writable_covers_prefix=True,
        )
        sim = self._sim()
        img_sha = hashlib.sha256(v3_coupled_img).hexdigest()
        sup_token = expected_confirmation_token(
            "PART-ECU_V2", img_sha, supersession_pair=("ECU_V2", "ECU_V3")
        )
        with tempfile.TemporaryDirectory() as bdir:
            pol = FlashPolicy(
                read_only=False,
                dry_run=False,
                allow_declared_supersession=True,
                require_readback_backup=True,
                backup_dir=Path(bdir),
            )
            outcome = self.fsm.write_rom(
                sim,
                None,
                v3_coupled_img,
                rom_definition=v3_coupled_def,
                policy=pol,
                confirmed=True,
                confirm_token=sup_token,
                mode="full",
                supersessions=self.supersessions,
            )
            self.assertFalse(outcome.ok)
            self.assertFalse(outcome.ecu_corrupted_possible)
            self.assertIn("post-splice checksum", outcome.error)
            self.assertEqual(sim.write_rom_calls, 0)
            self.assertEqual(sim.write_calls, 0)
            self.assertEqual(sim.rom_bytes, self.v2_img)

    def test_stage_a_hardening_bootloader_protected_prefix_conflicting_key32_and_cs_fallback(self) -> None:
        v3_sha = hashlib.sha256(self.v3_img).hexdigest()
        sup_token = expected_confirmation_token(
            "ECU_V2", v3_sha, supersession_pair=("ECU_V2", "ECU_V3")
        )
        with tempfile.TemporaryDirectory() as bdir:
            pol = FlashPolicy(
                read_only=False,
                dry_run=False,
                allow_declared_supersession=True,
                require_readback_backup=True,
                backup_dir=Path(bdir),
            )

            # 1. ECU in low-ROM bootloader mode rejected in Stage A
            sim_boot = self._sim(ecu_id="ECU_V2", rom_id="ECU_V2")
            sim_boot.corrupted = True
            pf_boot = self.fsm.preflight_write(
                sim_boot,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol,
                confirmed=True,
                confirm_token=sup_token,
                supersessions=self.supersessions,
                write_mode="full",
            )
            self.assertFalse(pf_boot.passed)
            self.assertIn(
                "bootloader",
                next(c for c in pf_boot.checks if c.code == "rom_supersession").detail.lower(),
            )

            # 2. splice_offset < provider protected_prefix_bytes rejected in Stage A
            sim_prot = self._sim(
                ecu_id="ECU_V2", rom_id="ECU_V2", protected_prefix_bytes=0x2000
            )
            pf_prot = self.fsm.preflight_write(
                sim_prot,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol,
                confirmed=True,
                confirm_token=sup_token,
                supersessions=self.supersessions,
                write_mode="full",
            )
            self.assertFalse(pf_prot.passed)
            self.assertIn(
                "protected_prefix_bytes",
                next(c for c in pf_prot.checks if c.code == "rom_supersession").detail,
            )

            # 3. Conflicting key32 vs key32_5fe0 in ident.extra rejected fail-closed
            sim_conflict = self._sim(ecu_id="ECU_V2", rom_id="ECU_V2")
            orig_ident = sim_conflict.identify_ecu()
            conflict_ident = FlashEcuIdentity(
                ecu_id=orig_ident.ecu_id,
                rom_id=orig_ident.rom_id,
                mcu=orig_ident.mcu,
                rom_size=orig_ident.rom_size,
                protocol=orig_ident.protocol,
                battery_voltage=orig_ident.battery_voltage,
                extra={"key32": "0x11223344", "key32_5fe0": "0x55667788"},
            )
            pf_conflict = self.fsm.preflight_write(
                sim_conflict,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol,
                confirmed=True,
                confirm_token=sup_token,
                ecu_identity=conflict_ident,
                supersessions=self.supersessions,
                write_mode="full",
            )
            self.assertFalse(pf_conflict.passed)
            self.assertIn(
                "conflicting ECU key32",
                next(c for c in pf_conflict.checks if c.code == "rom_supersession").detail,
            )

            # 4. Stage A checksum fallback to definition.checksum_layout when registry is empty
            empty_fsm = FlashStateMachine(checksum_registry=ChecksumRegistry())
            sim_ok = self._sim(ecu_id="ECU_V2", rom_id="ECU_V2")
            pf_fallback = empty_fsm.preflight_write(
                sim_ok,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol,
                confirmed=True,
                confirm_token=sup_token,
                supersessions=self.supersessions,
                write_mode="full",
            )
            self.assertTrue(pf_fallback.passed, pf_fallback.blocking_failures)
            self.assertTrue(
                next(c for c in pf_fallback.checks if c.code == "checksum_valid").passed
            )

            # 5. Live write outcome returns spliced rom_bytes
            out = empty_fsm.write_rom(
                sim_ok,
                None,
                self.v3_img,
                rom_definition=self.v3_def,
                policy=pol,
                confirmed=True,
                confirm_token=sup_token,
                mode="full",
                supersessions=self.supersessions,
            )
            self.assertTrue(out.ok, out.error)
            self.assertEqual(out.rom_bytes, self.v2_img[:0x1000] + self.v3_img[0x1000:])


class ShardedDefinitionPackTests(unittest.TestCase):
    """Tests for sharded-v1 manifest (index.json + per-layout *.romdef.json) packs."""

    def _write_sharded_pack(self, pack_dir: Path) -> None:
        pack_dir.mkdir(parents=True, exist_ok=True)
        (pack_dir / "layout_a.romdef.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "generated_by": "test-generator",
                    "roms": [
                        _rom_entry("ECU_V2", tables=[_sample_table("t1", 0x200)]),
                        _rom_entry("ECU_V2B", inherits_tables_from="ECU_V2"),
                    ],
                }
            ),
            encoding="utf-8",
        )
        (pack_dir / "layout_b.romdef.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "generated_by": "test-generator",
                    "roms": [
                        _rom_entry("ECU_V3", tables=[_sample_table("t2", 0x300)]),
                    ],
                }
            ),
            encoding="utf-8",
        )
        (pack_dir / "supersessions.romdef.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "generated_by": "test-generator",
                    "supersessions": {
                        "ECU_V2": _sample_supersession_dict("ECU_V2", "ECU_V3"),
                    },
                }
            ),
            encoding="utf-8",
        )
        (pack_dir / "index.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "pack_format": "sharded-v1",
                    "generated_by": "test-generator",
                    "shards": [
                        {"file": "layout_a.romdef.json", "roms": ["ECU_V2", "ECU_V2B"]},
                        {"file": "layout_b.romdef.json", "roms": ["ECU_V3"]},
                    ],
                    "supersessions_file": "supersessions.romdef.json",
                }
            ),
            encoding="utf-8",
        )

    def test_sharded_dir_index_zip_and_def_manager(self) -> None:
        from nulz.rom.defs import (
            default_definition_pack_path,
            is_sharded_index_file,
            load_sharded_rom_definition,
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pack_dir = root / "rom-defs"
            self._write_sharded_pack(pack_dir)
            # Stray unindexed shard must be ignored when index.json is authoritative.
            (pack_dir / "stray.romdef.json").write_text("{broken json", encoding="utf-8")

            self.assertTrue(is_sharded_index_file(pack_dir / "index.json"))
            self.assertEqual(default_definition_pack_path([root]), pack_dir)
            self.assertEqual(default_definition_pack_path([pack_dir]), pack_dir)

            for source in (pack_dir, pack_dir / "index.json"):
                pack = load_json_definition_pack(source)
                self.assertEqual(pack.rom_ids(), ("ECU_V2", "ECU_V2B", "ECU_V3"))
                v2 = pack.by_id("ECU_V2")
                v2b = pack.by_id("ECU_V2B")
                assert v2 is not None and v2b is not None
                self.assertEqual(v2b.tables, v2.tables)
                sup = pack.find_supersession("ECU_V2", "ECU_V3")
                self.assertIsNotNone(sup)

            # DefinitionManager & load_definition_pack
            mixed = load_definition_pack(pack_dir)
            self.assertEqual(mixed.rom_ids(), ("ECU_V2", "ECU_V2B", "ECU_V3"))
            mgr = DefinitionManager([DefinitionSourceEntry(path=str(pack_dir))])
            mgr_pack, statuses = mgr.load_all()
            self.assertTrue(statuses[0].loaded)
            self.assertEqual(statuses[0].rom_count, 3)
            self.assertEqual(mgr_pack.rom_ids(), ("ECU_V2", "ECU_V2B", "ECU_V3"))

            # ZIP archive containing sharded pack under nested prefix
            zip_path = root / "sharded.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                for name in (
                    "index.json",
                    "layout_a.romdef.json",
                    "layout_b.romdef.json",
                    "supersessions.romdef.json",
                ):
                    zf.write(pack_dir / name, arcname=f"data/rom-defs/{name}")
            zip_pack = load_json_definition_pack(zip_path)
            self.assertEqual(zip_pack.rom_ids(), ("ECU_V2", "ECU_V2B", "ECU_V3"))
            self.assertIsNotNone(zip_pack.find_supersession("ECU_V2", "ECU_V3"))

            # Lazy single-ROM load does not touch unrelated shards.
            (pack_dir / "layout_b.romdef.json").write_text("{corrupt", encoding="utf-8")
            lazy_v2b = load_sharded_rom_definition(pack_dir, "ECU_V2B")
            assert lazy_v2b is not None
            self.assertEqual(lazy_v2b.rom_id.xmlid, "ECU_V2B")
            self.assertEqual(len(lazy_v2b.tables), 1)
            self.assertIsNone(load_sharded_rom_definition(pack_dir, "NONEXISTENT"))

    def test_sharded_lazy_load_ignores_unrelated_cross_shard_siblings(self) -> None:
        from nulz.rom.defs import load_sharded_rom_definition

        with tempfile.TemporaryDirectory() as td:
            pack_dir = Path(td) / "rom-defs"
            pack_dir.mkdir()
            (pack_dir / "shard_a.romdef.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "roms": [
                            _rom_entry("BASE_A", tables=[_sample_table("t1", 0x100)]),
                            _rom_entry("UNRELATED_SIB", inherits_tables_from="BASE_C"),
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (pack_dir / "shard_b.romdef.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "roms": [_rom_entry("CHILD_B", inherits_tables_from="BASE_A")],
                    }
                ),
                encoding="utf-8",
            )
            (pack_dir / "index.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "pack_format": "sharded-v1",
                        "shards": [
                            {"file": "shard_a.romdef.json", "roms": ["BASE_A", "UNRELATED_SIB"]},
                            {"file": "shard_b.romdef.json", "roms": ["CHILD_B"]},
                            {"file": "shard_c.romdef.json", "roms": ["BASE_C"]},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            # shard_c.romdef.json does not even exist on disk; loading CHILD_B must succeed.
            child = load_sharded_rom_definition(pack_dir, "CHILD_B")
            assert child is not None
            self.assertEqual(child.rom_id.xmlid, "CHILD_B")
            self.assertEqual(len(child.tables), 1)

    def test_sharded_pack_fail_closed_rejections(self) -> None:
        from nulz.rom.providers import NativeJsonProvider

        with tempfile.TemporaryDirectory() as td:
            pack_dir = Path(td) / "rom-defs"
            self._write_sharded_pack(pack_dir)

            # Missing shard
            (pack_dir / "layout_b.romdef.json").unlink()
            with self.assertRaisesRegex(FileNotFoundError, "missing shard"):
                load_json_definition_pack(pack_dir)

            # Bool schema_version must be rejected (True == 1 in Python)
            self._write_sharded_pack(pack_dir)
            idx = json.loads((pack_dir / "index.json").read_text(encoding="utf-8"))
            idx["schema_version"] = True
            (pack_dir / "index.json").write_text(json.dumps(idx), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unsupported definition pack schema_version"):
                load_json_definition_pack(pack_dir)

            # Path traversal in shard filename
            self._write_sharded_pack(pack_dir)
            idx = json.loads((pack_dir / "index.json").read_text(encoding="utf-8"))
            idx["shards"][0]["file"] = "../escape.romdef.json"
            (pack_dir / "index.json").write_text(json.dumps(idx), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "path traversal"):
                load_json_definition_pack(pack_dir)

            # Unrelated index.json inside a ZIP must not be claimed by NativeJsonProvider
            non_sharded_zip = Path(td) / "unrelated.zip"
            with zipfile.ZipFile(non_sharded_zip, "w") as zf:
                zf.writestr("index.json", json.dumps({"unrelated": True}))
            self.assertFalse(NativeJsonProvider().can_load(non_sharded_zip))

            # Mismatched ROM list between index.json and shard contents
            self._write_sharded_pack(pack_dir)
            (pack_dir / "layout_b.romdef.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "roms": [_rom_entry("ECU_WRONG", tables=[_sample_table()])],
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(ValueError, "differs from index declaration"):
                load_json_definition_pack(pack_dir)


if __name__ == "__main__":
    unittest.main()
