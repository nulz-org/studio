"""Standalone SDK unit tests for ROM image resolvers, overlays, and zip limits."""

from __future__ import annotations

import tempfile
import unittest
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import nulz_studio_sdk as sdk
from nulz_studio_sdk import (
    PLUGIN_API_VERSION,
    VALID_ROM_MATCH_KINDS,
    LiveTuningRegistry,
    LiveTuningRomMeta,
    LiveTuningTableMeta,
    OverlayTableSpec,
    PluginHost,
    RomDefinitionOverlay,
    RomDefinitionOverlayRegistry,
    RomFeatureInfo,
    RomImageResolution,
    RomImageResolverRegistry,
    RomLiveTuningMeta,
    is_api_compatible,
    verify_plugin_contract,
)
from nulz_studio_sdk.host_loader import _MAX_ZIP_MEMBERS, _validate_zip_members

if TYPE_CHECKING:
    from nulz_studio_sdk.rom import RomDefinitionProtocol


def _write_plugin_dir(
    root: Path,
    *,
    plugin_id: str,
    code: str,
    capabilities: str,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "plugin.toml").write_text(
        f"[plugin]\n"
        f'id = "{plugin_id}"\n'
        f'name = "Overlay Test Plugin"\n'
        f'version = "1.0.0"\n'
        f'api_version = "1.5"\n'
        f'entrypoint = "plugin:create_plugin"\n'
        f"capabilities = {capabilities}\n",
        encoding="utf-8",
    )
    (root / "plugin.py").write_text(code, encoding="utf-8")
    return root


@dataclass(frozen=True)
class _FakeRomDef:
    live_tuning: LiveTuningRomMeta | None


class _AlwaysHandleLiveProvider:
    provider_id = "synth.live"
    display_name = "Synth Live"
    priority = 10

    def supports_rom(self, rom_def: Any) -> bool:
        del rom_def
        return True

    def create_manager(
        self,
        session: Any,
        controller: Any = None,
        **kwargs: Any,
    ) -> Any:
        del session, controller, kwargs
        return object()


class _SampleResolver:
    def __init__(self, resolver_id: str, priority: int) -> None:
        self.resolver_id = resolver_id
        self.display_name = f"Resolver {resolver_id}"
        self.priority = priority

    def resolve_image(
        self,
        image_bytes: bytes,
        *,
        base_definition: RomDefinitionProtocol | None = None,
        pack: Any = None,
    ) -> RomImageResolution | None:
        del image_bytes, base_definition, pack
        return None


class _SampleOverlayProvider:
    def __init__(self, provider_id: str, priority: int) -> None:
        self.provider_id = provider_id
        self.display_name = f"Overlay {provider_id}"
        self.priority = priority

    def resolve_overlay(
        self,
        image_bytes: bytes,
        base_definition: RomDefinitionProtocol,
    ) -> RomDefinitionOverlay | None:
        del image_bytes, base_definition
        return None


class RomOverlaySdkContractsTest(unittest.TestCase):
    def test_sdk_version_and_match_kind_contracts(self) -> None:
        maj, minor = sdk.parse_api_version(PLUGIN_API_VERSION)
        self.assertEqual(maj, 1)
        self.assertGreaterEqual(minor, 5)
        self.assertTrue(sdk.__version__.startswith(f"{PLUGIN_API_VERSION}."))
        self.assertIs(RomLiveTuningMeta, LiveTuningRomMeta)
        self.assertTrue(is_api_compatible("1.4", PLUGIN_API_VERSION))
        self.assertTrue(is_api_compatible("1.5", PLUGIN_API_VERSION))
        self.assertFalse(is_api_compatible(f"{maj}.{minor + 1}", PLUGIN_API_VERSION))
        self.assertEqual(
            VALID_ROM_MATCH_KINDS,
            frozenset({"known_stock", "calibration_variant", "patched", "superseded"}),
        )

    def test_dataclass_validation_and_immutability(self) -> None:
        feat = RomFeatureInfo(
            id="map_switching",
            label="Map Switching",
            source="synth.overlay",
            details={"slots": 4},
        )
        self.assertEqual(feat.details["slots"], 4)
        with self.assertRaises(TypeError):
            cast("Any", feat.details)["slots"] = 2

        with self.assertRaises(ValueError):
            RomFeatureInfo(id="", label="Empty", source="s")
        with self.assertRaises(ValueError):
            RomFeatureInfo(id="x", label=" ", source="s")
        with self.assertRaises(ValueError):
            OverlayTableSpec(id="", definition={"name": "T"})

        spec = OverlayTableSpec(
            id="slot2_timing",
            definition={"name": "Map 2 - Timing", "type": "3D", "address": "0x200"},
            feature_id="map_switching",
            compare_base_table_id="main_timing",
        )
        self.assertEqual(spec.definition["type"], "3D")
        with self.assertRaises(TypeError):
            cast("Any", spec.definition)["type"] = "2D"

        lt_rom = RomLiveTuningMeta(
            protocol="synth-ram",
            allowed_windows=((0xFFFF8000, 0xFFFF9000),),
            protocol_meta={"config_addr": 0x400, "pool_base": 0xFFFF8000, "pool_size": 0x1000},
        )
        lt_tbl = LiveTuningTableMeta(
            live_tunable=True,
            mode="ram_pool",
            protocol_meta={"slot_id": 0},
        )
        overlay = RomDefinitionOverlay(
            detected_features=(feat,),
            table_renames={"main_timing": "Map 1 - Timing"},
            added_tables=(spec,),
            live_tuning=lt_rom,
            table_live_tuning={"main_timing": lt_tbl},
        )
        self.assertFalse(overlay.is_empty)
        self.assertTrue(RomDefinitionOverlay().is_empty)
        self.assertEqual(overlay.table_renames["main_timing"], "Map 1 - Timing")
        with self.assertRaises(TypeError):
            cast("Any", overlay.table_renames)["other"] = "X"

        res = RomImageResolution(
            match_kind="patched",
            code_layout_id="code_layout_v1",
            checksum_layout_id="cs_layout_v1",
            base_xmlid="SYNTH_STOCK_A",
            overlay=overlay,
            warnings=("info note",),
            details={"fingerprint": "abc"},
        )
        self.assertEqual(res.resolved_xmlid, "SYNTH_STOCK_A")
        self.assertEqual(res.details["fingerprint"], "abc")

        with self.assertRaises(ValueError):
            RomImageResolution(match_kind=cast("Any", "invalid_kind"))

        # added_tables strictly accepts OverlayTableSpec or Mapping (not arbitrary objects).
        class _ArbitraryObj:
            id = "not_a_spec"

        with self.assertRaises(TypeError):
            RomDefinitionOverlay(added_tables=(cast("Any", _ArbitraryObj()),))

    def test_resolver_and_overlay_registries_ordering_and_unregister(self) -> None:
        res_reg = RomImageResolverRegistry()
        r_first = _SampleResolver("first", priority=10)
        r_second = _SampleResolver("second", priority=90)
        res_reg.register(r_second)
        res_reg.register(r_first)
        self.assertEqual([r.resolver_id for r in res_reg.providers()], ["first", "second"])
        with self.assertRaises(ValueError):
            res_reg.register(r_first, replace=False)
        res_reg.unregister("first")
        res_reg.unregister("missing")
        self.assertEqual([r.resolver_id for r in res_reg.providers()], ["second"])
        self.assertIs(res_reg.get("second"), r_second)
        self.assertIsNone(res_reg.get("first"))

        ov_reg = RomDefinitionOverlayRegistry()
        p1 = _SampleOverlayProvider("p1", priority=5)
        p2 = _SampleOverlayProvider("p2", priority=50)
        ov_reg.register(p2)
        ov_reg.register(p1)
        self.assertEqual([p.provider_id for p in ov_reg.providers()], ["p1", "p2"])
        with self.assertRaises(ValueError):
            ov_reg.register(p1, replace=False)
        ov_reg.unregister("p1")
        self.assertEqual([p.provider_id for p in ov_reg.providers()], ["p2"])
        self.assertIs(ov_reg.get("p2"), p2)

    def test_live_tuning_registry_gates_strictly_on_rom_live_tuning_meta(self) -> None:
        reg = LiveTuningRegistry()
        reg.register(_AlwaysHandleLiveProvider())
        stock_def: Any = _FakeRomDef(live_tuning=None)
        patched_def: Any = _FakeRomDef(live_tuning=RomLiveTuningMeta(protocol="synth-ram"))
        self.assertEqual(reg.for_rom(stock_def), ())
        self.assertEqual(len(reg.for_rom(patched_def)), 1)

    def test_plugin_context_registration_rollback_and_contract_verifier(self) -> None:
        plugin_code = """
from nulz_studio_sdk import (
    PluginManifest,
    RomDefinitionOverlay,
    RomFeatureInfo,
)

class _Resolver:
    resolver_id = "acme.resolver"
    display_name = "Acme Resolver"
    priority = 20

    def resolve_image(self, image_bytes, *, base_definition=None, pack=None):
        del image_bytes, base_definition, pack
        return None

class _OverlayProvider:
    provider_id = "acme.overlay"
    display_name = "Acme Overlay"
    priority = 20

    def resolve_overlay(self, image_bytes, base_definition):
        del image_bytes, base_definition
        return RomDefinitionOverlay(
            detected_features=(RomFeatureInfo(id="feat1", label="Feat 1", source="acme"),),
        )

class _Plugin:
    manifest = PluginManifest(
        plugin_id="acme.overlay",
        name="Overlay Test Plugin",
        version="1.0.0",
        api_version="1.5",
        capabilities=("rom_image_resolver", "rom_overlay_provider"),
    )

    def register_core(self, ctx):
        ctx.register_rom_image_resolver(_Resolver())
        ctx.register_rom_overlay_provider(_OverlayProvider())

def create_plugin():
    return _Plugin()
"""
        with tempfile.TemporaryDirectory() as tmp:
            pdir = _write_plugin_dir(
                Path(tmp) / "acme_overlay",
                plugin_id="acme.overlay",
                code=plugin_code,
                capabilities='["rom_image_resolver", "rom_overlay_provider"]',
            )
            report = verify_plugin_contract(pdir)
            self.assertTrue(report.passed, report.errors)
            self.assertEqual(
                report.owned_capabilities.get("rom_image_resolver"), ("acme.resolver",)
            )
            self.assertEqual(
                report.owned_capabilities.get("rom_overlay_provider"), ("acme.overlay",)
            )

            host = PluginHost()
            host.load_core(plugin_dirs=[Path(tmp)], include_entry_points=False)
            rec = host.status("acme.overlay")
            assert rec is not None
            self.assertEqual(rec.state, "loaded")
            self.assertEqual(
                [r.resolver_id for r in host.rom_image_resolvers.providers()], ["acme.resolver"]
            )
            self.assertEqual(
                [p.provider_id for p in host.rom_overlay_providers.providers()], ["acme.overlay"]
            )

            self.assertTrue(host.unload_plugin("acme.overlay"))
            self.assertEqual(host.rom_image_resolvers.providers(), ())
            self.assertEqual(host.rom_overlay_providers.providers(), ())

            # Declaring a capability without registering it produces a contract warning.
            pdir_missing = _write_plugin_dir(
                Path(tmp) / "acme_missing",
                plugin_id="acme.missing",
                code=(
                    "from nulz_studio_sdk import PluginManifest\n"
                    "class _P:\n"
                    "    manifest = PluginManifest(\n"
                    '        plugin_id="acme.missing", name="Missing", version="1.0.0",\n'
                    '        api_version="1.5", capabilities=("rom_overlay_provider",),\n'
                    "    )\n"
                    "    def register_core(self, ctx): pass\n"
                    "def create_plugin(): return _P()\n"
                ),
                capabilities='["rom_overlay_provider"]',
            )
            missing_report = verify_plugin_contract(pdir_missing)
            self.assertTrue(
                any(w.code == "unregistered_capability" for w in missing_report.warnings)
            )

    def test_plugin_zip_member_limit_supports_sharded_data_packs(self) -> None:
        self.assertGreaterEqual(_MAX_ZIP_MEMBERS, 4096)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            plugin_dir = tmp_path / "plugins"
            plugin_dir.mkdir()
            archive = plugin_dir / "sharded_pack.zip"
            with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(
                    "plugin.toml",
                    '[plugin]\nid = "acme.sharded"\nname = "Sharded"\nversion = "1.0.0"\n'
                    'api_version = "1.5"\nentrypoint = "plugin:create_plugin"\ncapabilities = []\n',
                )
                zf.writestr(
                    "plugin.py",
                    "from nulz_studio_sdk import PluginManifest\n"
                    "class _P:\n"
                    "    manifest = PluginManifest(\n"
                    '        plugin_id="acme.sharded", name="Sharded", version="1.0.0",\n'
                    '        api_version="1.5", capabilities=(),\n'
                    "    )\n"
                    "    def register_core(self, ctx): pass\n"
                    "def create_plugin(): return _P()\n",
                )
                for idx in range(600):
                    zf.writestr(f"data/overlays/layout_{idx:04d}.json", '{"tables": []}')

            with zipfile.ZipFile(archive, "r") as zf:
                _validate_zip_members(zf)

            host = PluginHost()
            host.load_core(plugin_dirs=[plugin_dir], include_entry_points=False)
            rec = host.status("acme.sharded")
            assert rec is not None
            self.assertEqual(rec.state, "loaded")

            # Exceeding _MAX_ZIP_MEMBERS is still rejected safely.
            oversized = tmp_path / "oversized.zip"
            with zipfile.ZipFile(oversized, "w", compression=zipfile.ZIP_STORED) as zf:
                zf.writestr("plugin.toml", '[plugin]\nid = "acme.too_many"\n')
                for idx in range(_MAX_ZIP_MEMBERS + 5):
                    zf.writestr(f"f/{idx}.txt", "")
            with zipfile.ZipFile(oversized, "r") as zf, self.assertRaises(ValueError):
                _validate_zip_members(zf)


if __name__ == "__main__":
    unittest.main()
