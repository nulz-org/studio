"""Standalone SDK unit tests for vehicle metadata and decoded factory-config contracts."""

from __future__ import annotations

import tempfile
import textwrap
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any, cast

import nulz_studio_sdk as sdk
import nulz_studio_sdk.api as sdk_api
import nulz_studio_sdk.rom as sdk_rom
import nulz_studio_sdk.rom_builder as rb


@dataclass(frozen=True)
class _MinimalApi16RomId:
    xmlid: str
    internal_id_address: int = 0
    internal_id_string: str = ""
    file_size: int = 1024
    checksum_module: str = ""


@dataclass(frozen=True)
class _StubRomId:
    xmlid: str
    internal_id_address: int = 0
    internal_id_string: str = ""
    file_size: int = 1024
    checksum_module: str = ""
    ecu_id: str = ""
    case_id: str = ""
    make: str = ""
    model: str = ""
    submodel: str = ""
    trim: str = ""
    family: str = ""
    market: str = ""
    year: str = ""
    engine: str = ""
    transmission: str = ""
    transmission_gears: str = ""
    drivetrain: str = ""
    cruise: str = ""
    memmodel: str = ""
    factory_options: MappingProxyType[str, Any] = field(
        default_factory=lambda: MappingProxyType({})
    )


@dataclass(frozen=True)
class _StubDef:
    rom_id: Any


class RomVehicleMetadataAndFlagsTest(unittest.TestCase):
    def test_public_exports_and_protocol_compatibility(self) -> None:
        for mod in (sdk, sdk_rom, sdk_api, rb):
            self.assertIn("RomVehicleMetadata", mod.__all__)
            self.assertIn("RomFactoryConfigFlag", mod.__all__)
            self.assertIs(mod.RomVehicleMetadata, rb.RomVehicleMetadata)
            self.assertIs(mod.RomFactoryConfigFlag, rb.RomFactoryConfigFlag)
        for mod in (sdk, sdk_rom, sdk_api):
            self.assertIn("RomIdMetadataProtocol", mod.__all__)
            self.assertIs(mod.RomIdMetadataProtocol, sdk_rom.RomIdMetadataProtocol)

        # Existing 5-property API 1.0-1.6 RomIdDef objects still satisfy RomIdDefProtocol.
        legacy_rid = _MinimalApi16RomId(xmlid="OLD16")
        self.assertIsInstance(legacy_rid, sdk.RomIdDefProtocol)
        self.assertNotIsInstance(legacy_rid, sdk.RomIdMetadataProtocol)

        stub = _StubRomId(xmlid="STUB01", make="Acme", model="Sedan", memmodel="MCU58")
        self.assertIsInstance(stub, sdk.RomIdDefProtocol)
        self.assertIsInstance(stub, sdk.RomIdMetadataProtocol)
        self.assertIs(sdk.RomIdDef, sdk.RomIdDefProtocol)

    def test_vehicle_metadata_validation_immutability_and_fallback(self) -> None:
        raw_details: dict[str, Any] = {"chassis": "V36", "tags": ["a", "b"]}
        meta = rb.RomVehicleMetadata(
            make="  Acme  ",
            model=" Sedan 350 ",
            submodel=" Sport ",
            trim=" Touring ",
            year=" 2008-2009 ",
            market=" JDM ",
            family=" Acme V6 ",
            engine=" 3.5L V6 ",
            transmission=" 7AT ",
            drivetrain=" 4WD ",
            mcu=" MCU59 ",
            case_id=" CASE01 ",
            ecu_id=" ECU01 ",
            details=raw_details,
        )
        raw_details["tags"].append("c")
        self.assertFalse(meta.is_empty)
        self.assertEqual(meta.make, "Acme")
        self.assertEqual(meta.model, "Sedan 350")
        self.assertEqual(meta.transmission, "7AT")
        self.assertEqual(meta.drivetrain, "4WD")
        self.assertEqual(meta.mcu, "MCU59")
        self.assertIsInstance(meta.details, MappingProxyType)
        self.assertEqual(meta.details["tags"], ("a", "b"))
        with self.assertRaises(TypeError):
            cast("Any", meta.details)["x"] = 1

        self.assertTrue(rb.RomVehicleMetadata().is_empty)
        with self.assertRaises(ValueError):
            rb.RomVehicleMetadata(make=cast("Any", 123))
        with self.assertRaises(TypeError):
            rb.RomVehicleMetadata(details=cast("Any", ["bad"]))

        # with_fallback fills only empty fields and preserves plugin-supplied values.
        partial = rb.RomVehicleMetadata(
            make="Acme",
            transmission="6MT",
            details={"override": "primary"},
        )
        fb = rb.RomVehicleMetadata(
            make="FallbackMake",
            model="Coupe",
            year="2009",
            transmission="5AT",
            mcu="MCU58",
            details={"override": "fallback", "extra": 7},
        )
        merged = partial.with_fallback(fb)
        self.assertEqual(merged.make, "Acme")
        self.assertEqual(merged.model, "Coupe")
        self.assertEqual(merged.year, "2009")
        self.assertEqual(merged.transmission, "6MT")
        self.assertEqual(merged.mcu, "MCU58")
        self.assertEqual(merged.details["override"], "primary")
        self.assertEqual(merged.details["extra"], 7)

    def test_vehicle_metadata_from_rom_id_full_family_and_duck_typed(self) -> None:
        self.assertIsNone(rb.RomVehicleMetadata.from_rom_id(None))
        self.assertIsNone(rb.RomVehicleMetadata.from_rom_id(SimpleNamespace(xmlid="EMPTY")))

        # Prefers transmission_gears over transmission and falls back to years when year empty.
        duck = SimpleNamespace(
            make="Acme",
            model="Coupe GT",
            submodel="Track",
            market="USDM",
            years="2009-2011",
            transmission="AT",
            transmission_gears="7AT",
            drivetrain="4WD",
            memmodel="MCU59",
            engine=12345,  # non-str safely ignored
        )
        full = rb.RomVehicleMetadata.from_rom_id(duck)
        assert full is not None
        self.assertEqual(full.make, "Acme")
        self.assertEqual(full.model, "Coupe GT")
        self.assertEqual(full.submodel, "Track")
        self.assertEqual(full.year, "2009-2011")
        self.assertEqual(full.market, "USDM")
        self.assertEqual(full.transmission, "7AT")
        self.assertEqual(full.drivetrain, "4WD")
        self.assertEqual(full.mcu, "MCU59")
        self.assertEqual(full.engine, "")

        # family_only never synthesizes donor make/model/submodel/engine; keeps explicit family/mcu.
        fam = rb.RomVehicleMetadata.from_rom_id(duck, family_only=True)
        assert fam is not None
        self.assertEqual(fam.family, "")
        self.assertEqual(fam.mcu, "MCU59")
        self.assertEqual(
            (fam.make, fam.model, fam.submodel, fam.engine, fam.year, fam.market),
            ("", "", "", "", "", ""),
        )
        self.assertEqual((fam.transmission, fam.drivetrain), ("", ""))

        duck_with_family = SimpleNamespace(
            make="Acme",
            model="Donor Coupe",
            family="Acme V6 Family",
            engine="3.7L V6",
            memmodel="MCU59",
        )
        fam_explicit = rb.RomVehicleMetadata.from_rom_id(duck_with_family, family_only=True)
        assert fam_explicit is not None
        self.assertEqual(
            (fam_explicit.family, fam_explicit.mcu, fam_explicit.engine),
            ("Acme V6 Family", "MCU59", ""),
        )

    def test_factory_config_flag_validation_and_display_text(self) -> None:
        raw: dict[str, Any] = {"bit": 3, "masks": [0x08]}
        flag = rb.RomFactoryConfigFlag(
            key=" knock_sensor ",
            label=" Knock Sensor ",
            value=" Dual-bank ",
            enabled=True,
            address=0x8A7C,
            raw_value=0x08,
            details=raw,
        )
        raw["masks"].append(0x10)
        self.assertEqual(
            (flag.key, flag.label, flag.value), ("knock_sensor", "Knock Sensor", "Dual-bank")
        )
        self.assertEqual(flag.address, 0x8A7C)
        self.assertEqual(flag.raw_value, 0x08)
        self.assertEqual(flag.source, "image_bytes")
        self.assertEqual(flag.details["masks"], (0x08,))
        self.assertEqual(flag.display_text, "Knock Sensor: Dual-bank")

        # display_text formatting variations
        self.assertEqual(
            rb.RomFactoryConfigFlag("vdc", "VDC", "Enabled", enabled=True).display_text, "VDC"
        )
        self.assertEqual(
            rb.RomFactoryConfigFlag("vdc", "VDC", "VDC", enabled=True).display_text, "VDC"
        )
        self.assertEqual(
            rb.RomFactoryConfigFlag("vdc", "VDC", "Disabled", enabled=False).display_text,
            "VDC: Disabled",
        )
        self.assertEqual(
            rb.RomFactoryConfigFlag(
                "cruise", "Cruise", "Modern Adaptive", enabled=True, summary="Modern Adaptive"
            ).display_text,
            "Modern Adaptive",
        )

        # Invalid arguments fail closed
        flag_cls: Any = rb.RomFactoryConfigFlag
        for bad_kw in (
            {"key": ""},
            {"label": "  "},
            {"value": ""},
            {"enabled": 1},
            {"address": -1},
            {"address": True},
            {"raw_value": -1},
            {"raw_value": False},
            {"summary": 42},
            {"source": 99},
        ):
            with self.assertRaises(ValueError):
                flag_cls(**{"key": "k", "label": "L", "value": "V", **bad_kw})
        with self.assertRaises(TypeError):
            rb.RomFactoryConfigFlag("k", "L", "V", details=cast("Any", ["not-a-map"]))

    def test_inspection_metadata_validation_and_resolution_scenarios(self) -> None:
        # 1. Backward-compatible defaults (existing API 1.6 plugins omit new fields)
        legacy = rb.RomBuilderInspection("acme.rb", True, rom_id="ROM01")
        self.assertIsNone(legacy.vehicle)
        self.assertEqual(legacy.factory_config, ())
        self.assertIsNone(legacy.target_vehicle)
        self.assertEqual(legacy.target_factory_config, ())
        self.assertIsNone(legacy.resolved_vehicle())
        self.assertIsNone(legacy.resolved_target_vehicle())
        self.assertIsNone(legacy.factory_config_by_key("cruise"))
        self.assertIsNone(legacy.target_factory_config_by_key("cruise"))

        # Validation rejects bad types and duplicate keys (case-insensitive)
        f1 = rb.RomFactoryConfigFlag("cruise", "Cruise", "Standard")
        f_dup = rb.RomFactoryConfigFlag("Cruise", "Cruise", "Adaptive")
        with self.assertRaises(TypeError):
            rb.RomBuilderInspection("acme.rb", True, vehicle=cast("Any", {}))
        with self.assertRaises(TypeError):
            rb.RomBuilderInspection("acme.rb", True, target_vehicle=cast("Any", {}))
        with self.assertRaises(TypeError):
            rb.RomBuilderInspection("acme.rb", True, factory_config=cast("Any", "bad"))
        with self.assertRaises(TypeError):
            rb.RomBuilderInspection("acme.rb", True, factory_config=cast("Any", ("bad",)))
        with self.assertRaises(ValueError):
            rb.RomBuilderInspection("acme.rb", True, factory_config=(f1, f_dup))
        with self.assertRaises(ValueError):
            rb.RomBuilderInspection("acme.rb", True, target_factory_config=(f1, f_dup))

        # 2. Known stock fallback from legacy base_definition.rom_id
        legacy_rid = _StubRomId(
            xmlid="STK01",
            make="Acme",
            model="Sedan 250",
            submodel="2.5L",
            market="JDM",
            year="2008",
            transmission="5AT",
            memmodel="MCU58",
        )
        insp_fb = rb.RomBuilderInspection(
            "acme.rb",
            True,
            rom_id="STK01",
            resolution=sdk.RomImageResolution(
                match_kind="known_stock",
                base_definition=_StubDef(legacy_rid),
                base_xmlid="STK01",
            ),
            factory_config=(f1,),
        )
        self.assertIs(insp_fb.factory_config_by_key("CRUISE"), f1)
        rv = insp_fb.resolved_vehicle()
        assert rv is not None
        self.assertEqual(
            (rv.make, rv.model, rv.submodel, rv.year, rv.market),
            ("Acme", "Sedan 250", "2.5L", "2008", "JDM"),
        )
        self.assertEqual((rv.transmission, rv.mcu), ("5AT", "MCU58"))

        # 3. calibration_variant does NOT leak donor model/year/market/transmission/drivetrain
        donor_rid = _StubRomId(
            xmlid="DONOR01",
            make="Acme",
            model="Donor Sedan",
            submodel="E37",
            year="2010",
            market="JDM",
            transmission="7AT",
            drivetrain="4WD",
            memmodel="MCU59",
        )
        insp_cv_rich = rb.RomBuilderInspection(
            "acme.rb",
            True,
            rom_id="UNK99",
            resolution=sdk.RomImageResolution(
                match_kind="calibration_variant",
                base_definition=_StubDef(donor_rid),
                base_xmlid="DONOR01",
            ),
            vehicle=rb.RomVehicleMetadata(family="Acme V6 Series", engine="3.7L V6"),
        )
        cv_meta = insp_cv_rich.resolved_vehicle()
        assert cv_meta is not None
        self.assertEqual(cv_meta.family, "Acme V6 Series")
        self.assertEqual(cv_meta.engine, "3.7L V6")
        self.assertEqual(cv_meta.mcu, "MCU59")
        self.assertEqual(
            (cv_meta.model, cv_meta.year, cv_meta.market, cv_meta.transmission, cv_meta.drivetrain),
            ("", "", "", "", ""),
        )

        # calibration_variant fallback when plugin omits vehicle: only explicit family + mcu
        insp_cv_fb = rb.RomBuilderInspection(
            "acme.rb",
            True,
            rom_id="UNK99",
            resolution=sdk.RomImageResolution(
                match_kind="calibration_variant",
                base_definition=_StubDef(donor_rid),
                base_xmlid="DONOR01",
            ),
        )
        cv_fb = insp_cv_fb.resolved_vehicle()
        assert cv_fb is not None
        self.assertEqual(cv_fb.family, "")
        self.assertEqual(cv_fb.mcu, "MCU59")
        self.assertEqual(
            (cv_fb.make, cv_fb.model, cv_fb.submodel, cv_fb.engine),
            ("", "", "", ""),
        )
        self.assertEqual(
            (cv_fb.year, cv_fb.market, cv_fb.transmission, cv_fb.drivetrain),
            ("", "", "", ""),
        )

        # 4. Authoritative plugin vehicle restricts fallback to neutral IDs (no submodel leak)
        legacy_sub_rid = _StubRomId(
            xmlid="EX3501",
            ecu_id="1EX3501",
            case_id="CASE77",
            make="Acme",
            model="Crossover 35",
            submodel="E35H",
            year="2008",
            market="JDM",
            transmission="5AT",
            memmodel="MCU58",
        )
        insp_auth = rb.RomBuilderInspection(
            "acme.rb",
            True,
            rom_id="EX3501",
            resolution=sdk.RomImageResolution(
                match_kind="known_stock",
                base_definition=_StubDef(legacy_sub_rid),
                base_xmlid="EX3501",
            ),
            vehicle=rb.RomVehicleMetadata(
                make="Acme",
                model="Crossover 35",
                engine="3.5L V6 (E35H)",
            ),
        )
        auth_meta = insp_auth.resolved_vehicle()
        assert auth_meta is not None
        self.assertEqual(auth_meta.submodel, "")
        self.assertEqual((auth_meta.year, auth_meta.market, auth_meta.transmission), ("", "", ""))
        self.assertEqual(
            (auth_meta.mcu, auth_meta.case_id, auth_meta.ecu_id), ("MCU58", "CASE77", "1EX3501")
        )

        # 5. Fail-closed fallback rejects mismatched or empty xmlid/ecu_id base_definition
        mismatched = rb.RomBuilderInspection(
            "acme.rb",
            True,
            rom_id="OTHER99",
            resolution=sdk.RomImageResolution(
                match_kind="known_stock",
                base_definition=_StubDef(legacy_sub_rid),
            ),
        )
        self.assertIsNone(mismatched.resolved_vehicle())

        empty_id_rid = _StubRomId(xmlid="", make="Acme", model="Ghost", memmodel="MCU58")
        empty_id_insp = rb.RomBuilderInspection(
            "acme.rb",
            True,
            rom_id="SRC01",
            supersession=sdk.RomSupersession(source="SRC01", target="TGT02"),
            resolution=sdk.RomImageResolution(
                match_kind="superseded",
                base_definition=_StubDef(empty_id_rid),
            ),
        )
        self.assertIsNone(empty_id_insp.resolved_vehicle())
        self.assertIsNone(empty_id_insp.resolved_target_vehicle())

        sup_no_rule = rb.RomBuilderInspection(
            "acme.rb",
            True,
            rom_id="SRC01",
            resolution=sdk.RomImageResolution(
                match_kind="superseded",
                base_definition=_StubDef(_StubRomId(xmlid="TGT02", make="Acme", model="Target")),
                base_xmlid="TGT02",
            ),
        )
        self.assertIsNone(sup_no_rule.resolved_vehicle())

        # ecu_id match succeeds when insp.rom_id holds ecu_id rather than xmlid.
        ecu_match_insp = rb.RomBuilderInspection(
            "acme.rb",
            True,
            rom_id="1EX3501",
            resolution=sdk.RomImageResolution(
                match_kind="known_stock",
                base_definition=_StubDef(legacy_sub_rid),
            ),
        )
        ecu_meta = ecu_match_insp.resolved_vehicle()
        assert ecu_meta is not None and ecu_meta.model == "Crossover 35"

        # 6. Superseded: target base_definition populates target, never pollutes source
        sup = sdk.RomSupersession(source="SRC01", target="TGT02", mcu="MCU58")
        target_rid = _StubRomId(
            xmlid="TGT02",
            make="Acme",
            model="Sedan 250",
            year="2009",
            market="JDM",
            transmission_gears="5AT",
            drivetrain="2WD",
            memmodel="MCU58",
        )
        insp_sup = rb.RomBuilderInspection(
            "acme.rb",
            True,
            rom_id="SRC01",
            supersession=sup,
            resolution=sdk.RomImageResolution(
                match_kind="superseded",
                base_definition=_StubDef(target_rid),
                base_xmlid="TGT02",
            ),
            target_factory_config=(f1,),
        )
        src_meta = insp_sup.resolved_vehicle()
        tgt_meta = insp_sup.resolved_target_vehicle()
        assert src_meta is not None and tgt_meta is not None
        self.assertEqual((src_meta.make, src_meta.model, src_meta.mcu), ("", "", "MCU58"))
        self.assertEqual(
            (tgt_meta.make, tgt_meta.model, tgt_meta.year, tgt_meta.transmission),
            ("Acme", "Sedan 250", "2009", "5AT"),
        )
        self.assertIs(insp_sup.target_factory_config_by_key("cruise"), f1)

    def test_existing_api_1_6_rom_builder_plugin_passes_under_api_1_7(self) -> None:
        code = textwrap.dedent(
            """\
            import nulz_studio_sdk as sdk
            class _LegacyBuilder:
                provider_id = "acme.legacy_16"
                display_name = "Legacy 1.6 Builder"
                def capabilities(self):
                    return sdk.RomBuilderCapabilities()
                def inspect(self, image, /, **kw):
                    return sdk.RomBuilderInspection(
                        self.provider_id, True, image_size=len(image), rom_id="LEG16"
                    )
                def plan(self, image, req, /, **kw):
                    return sdk.RomBuilderPlan(self.provider_id, True)
                def build(self, image, req, /, **kw):
                    return sdk.RomBuilderResult(self.provider_id, image)
            class _Plugin:
                manifest = sdk.PluginManifest(
                    "acme.legacy_16",
                    "Legacy 1.6 Plugin",
                    "1.0.0",
                    api_version="1.6",
                    capabilities=("rom_builder",),
                )
                def register_core(self, ctx):
                    ctx.register_rom_builder(_LegacyBuilder())
            def create_plugin():
                return _Plugin()
            """
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "legacy_16"
            root.mkdir()
            (root / "plugin.toml").write_text(
                '[plugin]\nid = "acme.legacy_16"\nname = "Legacy 1.6 Plugin"\n'
                'version = "1.0.0"\napi_version = "1.6"\nentrypoint = "plugin:create_plugin"\n'
                'capabilities = ["rom_builder"]\n',
                encoding="utf-8",
            )
            (root / "plugin.py").write_text(code, encoding="utf-8")
            report = sdk.verify_plugin_contract(root)
            self.assertTrue(report.passed, [i.message for i in report.issues])
            self.assertEqual(report.warnings, ())


if __name__ == "__main__":
    unittest.main()
