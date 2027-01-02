"""Unit tests for extended RomIdDef vehicle/trim metadata and JSON parsing."""

from __future__ import annotations

import unittest
from types import MappingProxyType
from typing import Any, cast

from nulz_studio_sdk import (
    RomBuilderInspection,
    RomIdDefProtocol,
    RomIdMetadataProtocol,
    RomImageResolution,
    RomImageResolverRegistry,
    RomSupersession,
    RomVehicleMetadata,
)

from nulz.rom.defs import parse_rom_definition_dict
from nulz.rom.models import RomDefinition, RomDefinitionPack, RomIdDef
from nulz.rom.overlays import resolve_rom_image


class RomIdDefMetadataTest(unittest.TestCase):
    def test_rom_id_def_satisfies_sdk_protocol_and_preserves_hashability(self) -> None:
        raw_opts: dict[str, Any] = {"stability_control": True, "nested": ["a", "b"]}
        rid = RomIdDef(
            xmlid="META01",
            internal_id_address=0x8000,
            internal_id_string="META01",
            make="Acme",
            model="Sedan 350",
            submodel="Sport",
            trim="Touring",
            market="JDM",
            year="2008-2009",
            engine="3.5L V6",
            transmission="AT",
            transmission_gears="7AT",
            drivetrain="4WD",
            cruise="Adaptive",
            memmodel="MCU59",
            factory_options=raw_opts,
        )
        raw_opts["nested"].append("c")
        self.assertIsInstance(rid, RomIdDefProtocol)
        self.assertIsInstance(rid, RomIdMetadataProtocol)
        self.assertIsInstance(rid.factory_options, MappingProxyType)
        self.assertEqual(rid.factory_options["nested"], ("a", "b"))
        with self.assertRaises(TypeError):
            cast("Any", rid.factory_options)["new"] = 1

        # Hashability is preserved while equality still compares factory_options.
        self.assertIsInstance(hash(rid), int)
        rid_diff_opts = RomIdDef(
            xmlid="META01",
            internal_id_address=0x8000,
            internal_id_string="META01",
            make="Acme",
            model="Sedan 350",
            submodel="Sport",
            trim="Touring",
            market="JDM",
            year="2008-2009",
            engine="3.5L V6",
            transmission="AT",
            transmission_gears="7AT",
            drivetrain="4WD",
            cruise="Adaptive",
            memmodel="MCU59",
            factory_options={"stability_control": False},
        )
        self.assertNotEqual(rid, rid_diff_opts)

        # SDK fallback helper extracts enriched metadata cleanly.
        meta = RomVehicleMetadata.from_rom_id(rid)
        assert meta is not None
        self.assertEqual(meta.make, "Acme")
        self.assertEqual(meta.model, "Sedan 350")
        self.assertEqual(meta.trim, "Touring")
        self.assertEqual(meta.engine, "3.5L V6")
        self.assertEqual(meta.transmission, "7AT")
        self.assertEqual(meta.drivetrain, "4WD")
        self.assertEqual(meta.mcu, "MCU59")

    def test_parse_rom_definition_dict_reads_new_optional_fields_and_legacy_defs(self) -> None:
        enriched = parse_rom_definition_dict(
            {
                "rom_id": {
                    "xmlid": "ENR01",
                    "internal_id_address": 0x100,
                    "internal_id_string": "ENR01",
                    "file_size": 0x1000,
                    "make": "Acme",
                    "model": "Coupe 370",
                    "submodel": "Base",
                    "trim": "Track",
                    "family": "Acme V6 Coupe Family",
                    "years": "2009-2011",
                    "market": "USDM",
                    "engine": "3.7L V6",
                    "transmission": "MT",
                    "transmission_gears": "6MT",
                    "drivetrain": "2WD",
                    "cruise": "Standard",
                    "memmodel": "MCU59",
                    "factory_options": {"stability_control": True, "speed_limiter": False},
                },
                "tables": [],
            }
        )
        rid = enriched.rom_id
        self.assertEqual(rid.year, "2009-2011")
        self.assertEqual(rid.engine, "3.7L V6")
        self.assertEqual(rid.trim, "Track")
        self.assertEqual(rid.family, "Acme V6 Coupe Family")
        self.assertEqual(rid.transmission_gears, "6MT")
        self.assertEqual(rid.drivetrain, "2WD")
        self.assertEqual(rid.cruise, "Standard")
        self.assertEqual(
            dict(rid.factory_options), {"stability_control": True, "speed_limiter": False}
        )

        # Legacy definition without any new metadata fields loads cleanly.
        legacy = parse_rom_definition_dict(
            {
                "rom_id": {
                    "xmlid": "LEG01",
                    "internal_id_address": 0x100,
                    "internal_id_string": "LEG01",
                    "file_size": 0x1000,
                    "year": 2008,
                },
                "tables": [],
            }
        )
        self.assertEqual(legacy.rom_id.year, "2008")
        self.assertEqual(legacy.rom_id.drivetrain, "")
        self.assertEqual(legacy.rom_id.transmission_gears, "")
        self.assertEqual(legacy.rom_id.cruise, "")
        self.assertEqual(dict(legacy.rom_id.factory_options), {})

        # Invalid field types fail closed (including list/bool/float/dict in year/years).
        for bad_payload in (
            {"drivetrain": ["4WD"]},
            {"factory_options": ["not-an-object"]},
            {"years": [2008, 2009]},
            {"year": True},
            {"year": 2008.5},
            {"year": {"from": 2008}},
        ):
            with self.assertRaises(ValueError):
                RomIdDef.from_dict(
                    {
                        "xmlid": "BAD01",
                        "internal_id_address": 0,
                        "file_size": 16,
                        **bad_payload,
                    }
                )

    def test_resolve_rom_image_attaches_base_definition_for_api_1_6_builder_fallback(self) -> None:
        tgt_def = RomDefinition(
            rom_id=RomIdDef(
                xmlid="TGT02",
                internal_id_address=0,
                internal_id_string="TGT02",
                file_size=64,
                make="Acme",
                model="Sedan 250",
                year="2009",
                market="JDM",
                transmission_gears="5AT",
                drivetrain="2WD",
                memmodel="MCU58",
            ),
            checksum_layout=None,
            tables=(),
        )
        stock_def = RomDefinition(
            rom_id=RomIdDef(
                xmlid="STK01",
                internal_id_address=0,
                internal_id_string="STK01",
                file_size=64,
                make="Acme",
                model="Coupe 350",
                year="2008",
                market="USDM",
                transmission="6MT",
                memmodel="MCU58",
            ),
            checksum_layout=None,
            tables=(),
        )
        pack = RomDefinitionPack(schema_version=1, source_path=None, roms=(stock_def, tgt_def))

        class _XmlIdOnlyResolver:
            resolver_id = "acme.xmlid_only"
            display_name = "XMLID Only Resolver"

            def resolve_image(self, image: bytes, /, *, base_definition=None, pack=None):
                del base_definition, pack
                if image.startswith(b"SRC01"):
                    return RomImageResolution(
                        match_kind="superseded",
                        code_layout_id="lay_a",
                        base_xmlid="TGT02",
                    )
                if image.startswith(b"STK01"):
                    return RomImageResolution(
                        match_kind="known_stock",
                        code_layout_id="lay_a",
                        base_xmlid="STK01",
                    )
                return None

        reg = RomImageResolverRegistry((_XmlIdOnlyResolver(),))

        # 1. Known stock resolver omitting base_definition gets materialized base_definition.
        base_stk, res_stk = resolve_rom_image(
            b"STK01".ljust(64, b"\x00"), pack, resolver_registry=reg
        )
        assert base_stk is stock_def and res_stk is not None
        self.assertIs(res_stk.base_definition, stock_def)
        insp_stk = RomBuilderInspection("acme.legacy_16", True, resolution=res_stk, rom_id="STK01")
        rv_stk = insp_stk.resolved_vehicle()
        assert rv_stk is not None
        self.assertEqual(
            (rv_stk.make, rv_stk.model, rv_stk.transmission, rv_stk.mcu),
            ("Acme", "Coupe 350", "6MT", "MCU58"),
        )

        # 2. Superseded resolver referencing target populates target only, never source.
        base_sup, res_sup = resolve_rom_image(
            b"SRC01".ljust(64, b"\x00"), pack, resolver_registry=reg
        )
        assert base_sup is tgt_def and res_sup is not None
        self.assertIs(res_sup.base_definition, tgt_def)
        insp_sup = RomBuilderInspection(
            "acme.legacy_16",
            True,
            resolution=res_sup,
            rom_id="SRC01",
            supersession=RomSupersession(source="SRC01", target="TGT02", mcu="MCU58"),
        )
        rv_src = insp_sup.resolved_vehicle()
        rv_tgt = insp_sup.resolved_target_vehicle()
        assert rv_src is not None and rv_tgt is not None
        self.assertEqual((rv_src.make, rv_src.model, rv_src.mcu), ("", "", "MCU58"))
        self.assertEqual(
            (rv_tgt.make, rv_tgt.model, rv_tgt.transmission), ("Acme", "Sedan 250", "5AT")
        )


if __name__ == "__main__":
    unittest.main()
