"""Unit tests for fail-closed ROM supersession (#286) and table deduplication (#287 A1)."""

from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any, cast

from nulz.flashing import (
    expected_confirmation_token,
)
from nulz.rom import (
    DefinitionManager,
    DefinitionSourceEntry,
    RomDefinitionPack,
    RomSupersession,
    default_format_registry,
    load_definition_pack,
    load_json_definition_pack,
)
from nulz.rom.defs import parse_definition_pack_document
from tests._supersession_helpers import (
    _rom_entry,
    _sample_supersession_dict,
    _sample_table,
)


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
            self.assertIsNotNone(
                zip_pack.find_supersession("PART-ECU_V2", "ECU_V3", part_prefixes=("PART-",))
            )

            prov = default_format_registry().provider_for(zip_path)
            assert prov is not None
            prov_pack = prov.load(zip_path)
            self.assertIn("ECU_V2", prov_pack.supersessions)
            self.assertIsNotNone(
                load_definition_pack(zip_path).find_supersession("ECU_V2", "ECU_V3")
            )

    def test_supersession_validation_and_multihop_rejections(self) -> None:
        # Empty source / target
        with self.assertRaises(ValueError):
            RomSupersession(source="", target="ECU_V3")
        with self.assertRaises(ValueError):
            RomSupersession(source="ECU_V2", target="  ")
        # Reject identical source and target identifiers.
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
                        "supersessions": [
                            _sample_supersession_dict("ECU_V2", "ECU_V3", bl_sha256="a" * 64)
                        ],
                    }
                ),
                encoding="utf-8",
            )
            sup_a_dup.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "supersessions": [
                            _sample_supersession_dict("ECU_V2", "ECU_V3", bl_sha256="a" * 64)
                        ],
                    }
                ),
                encoding="utf-8",
            )
            sup_conflict.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "supersessions": [
                            _sample_supersession_dict("ECU_V2", "ECU_V3", bl_sha256="b" * 64)
                        ],
                    }
                ),
                encoding="utf-8",
            )
            sup_chain.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "supersessions": [
                            _sample_supersession_dict("ECU_V3", "ECU_V4", bl_sha256="c" * 64)
                        ],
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
        # 1. Sentinel values rejected: empty token, 0x0/0xFFFFFFFF key32, all-0/all-f SHA-256.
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
        sup_null_doc["notes"] = None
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
        self.assertEqual(parsed.notes, "")

        sup_bad_str = _sample_supersession_dict("ECU_V2", "ECU_V3")
        sup_bad_str["trim_scope"] = 12345
        with self.assertRaisesRegex(ValueError, "must be a string or null"):
            parse_definition_pack_document({"schema_version": 1, "supersessions": [sup_bad_str]})

        # 4. find_supersession rejects ambiguous part_prefixes match even when one matches directly
        sup_short = RomSupersession(source="CAL01A", target="CAL02A")
        sup_prefixed = RomSupersession(source="PARTCAL01A", target="CAL02A")
        pack_ambig = RomDefinitionPack(
            schema_version=1,
            source_path=None,
            roms=(),
            supersessions={"CAL01A": sup_short, "PARTCAL01A": sup_prefixed},
        )
        self.assertIsNone(pack_ambig.find_supersession("CAL01A", "CAL02A", part_prefixes=("PART",)))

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
            expected_confirmation_token("ECU_V2", "a" * 64, supersession_pair=cast("Any", 123))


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
