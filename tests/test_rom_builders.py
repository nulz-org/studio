"""Core integration tests for Plugin API 1.6 ROM builder and flash write-constraint facades."""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from typing import Any

import nulz_studio_sdk as sdk

from nulz.flashing import (
    FlashPolicy,
    FlashPreflightCheck,
    FlashPreflightReport,
    FlashWriteConstraints,
    ProtectedWriteWindow,
)
from nulz.flashing.types import (
    FlashWriteConstraints as TypesFlashWriteConstraints,
)
from nulz.flashing.types import (
    ProtectedWriteWindow as TypesProtectedWriteWindow,
)
from nulz.plugins import (
    PLUGIN_API_VERSION,
    FlashProvider,
    FlashResult,
    PluginContext,
    PluginHost,
    PluginManifest,
    RomBuilderCapabilities,
    RomBuilderInspection,
    RomBuilderPlan,
    RomBuilderProvider,
    RomBuilderRegistry,
    RomBuilderRequest,
    RomBuilderResult,
    RomFactoryConfigFlag,
    RomVehicleMetadata,
    verify_plugin_contract,
)
from nulz.plugins.api import (
    RomBuilderProvider as ApiRomBuilderProvider,
)
from nulz.plugins.api import (
    RomBuilderRegistry as ApiRomBuilderRegistry,
)
from nulz.plugins.api import (
    RomFactoryConfigFlag as ApiRomFactoryConfigFlag,
)
from nulz.plugins.api import (
    RomVehicleMetadata as ApiRomVehicleMetadata,
)
from nulz.rom import (
    RomBuilderProvider as RomInitBuilderProvider,
)
from nulz.rom import (
    RomBuilderRegistry as RomInitBuilderRegistry,
)
from nulz.rom.providers import (
    RomBuilderProvider as RomProvidersBuilderProvider,
)
from nulz.rom.providers import (
    RomBuilderRegistry as RomProvidersBuilderRegistry,
)


class _LegacyFlashProvider:
    """API 1.0..1.5 FlashProvider without optional evaluate_write_constraints hook."""

    provider_id = "synth.legacy_flash"
    display_name = "Legacy Flash Provider"
    supported_ecus = ("ECU-A",)

    def read_rom(self, connection: Any, *, on_progress: Any = None) -> bytes:
        del connection, on_progress
        return b"\x00" * 64

    def write_rom(
        self,
        connection: Any,
        image: bytes,
        *,
        confirmed: bool = False,
        on_progress: Any = None,
    ) -> FlashResult:
        del connection, image, confirmed, on_progress
        return FlashResult(ok=True)

    def verify_rom(self, connection: Any, image: bytes) -> FlashResult:
        del connection, image
        return FlashResult(ok=True)


class _ConstraintAwareFlashProvider(_LegacyFlashProvider):
    """API 1.6 FlashProvider implementing optional evaluate_write_constraints hook."""

    provider_id = "synth.constraint_flash"
    display_name = "Constraint Flash Provider"

    def evaluate_write_constraints(
        self,
        image: bytes,
        *,
        reference_image: bytes | None = None,
        resolution: Any = None,
        rom_definition: Any = None,
    ) -> FlashWriteConstraints | None:
        del reference_image, resolution, rom_definition
        if image.startswith(b"CALPATCH"):
            return FlashWriteConstraints(
                requires_full_write=True,
                full_write_reason="Patch occupies calibration region window",
                cal_only_blocked_windows=(
                    ProtectedWriteWindow(
                        start=0x008200,
                        end=0x010000,
                        label="lower_window",
                        reason="Patch code inside calibration envelope",
                    ),
                ),
                flash_command_hint="full_write",
            )
        return FlashWriteConstraints()


class _CoreDemoBuilder:
    provider_id = "acme.core_builder"
    display_name = "Acme Core Builder"
    priority = 20

    def capabilities(self) -> RomBuilderCapabilities:
        return RomBuilderCapabilities(
            supports_plan=True,
            supports_build=True,
            supports_rebuild=True,
            supports_rollback_to_stock=True,
            supported_match_kinds=("known_stock", "calibration_variant", "patched"),
        )

    def inspect(
        self,
        image: bytes,
        *,
        resolution: Any = None,
        base_definition: Any = None,
    ) -> RomBuilderInspection | None:
        del base_definition
        return RomBuilderInspection(
            provider_id=self.provider_id,
            supported=True,
            resolution=resolution,
            source_sha256=hashlib.sha256(image).hexdigest(),
            image_size=len(image),
            rom_id="TEST01",
            code_layout_id="layout_a",
        )

    def plan(
        self,
        image: bytes,
        request: RomBuilderRequest,
        *,
        resolution: Any = None,
        base_definition: Any = None,
    ) -> RomBuilderPlan:
        del image, resolution, base_definition
        return RomBuilderPlan(
            provider_id=self.provider_id,
            valid=True,
            action_kind="build" if request.selected_features else "noop",
            effective_features=request.selected_features,
            added_features=request.selected_features,
        )

    def build(
        self,
        image: bytes,
        request: RomBuilderRequest,
        *,
        resolution: Any = None,
        base_definition: Any = None,
        on_progress: Any = None,
        is_cancelled: Any = None,
    ) -> RomBuilderResult:
        del resolution, base_definition, on_progress, is_cancelled
        out = bytes(image) + b"\xaa"
        return RomBuilderResult(
            provider_id=self.provider_id,
            rom_bytes=out,
            effective_features=request.selected_features,
            suggested_filename="TEST01_custom.bin",
        )


class _CoreDemoPlugin:
    manifest = PluginManifest(
        plugin_id="acme.core_builder_plugin",
        name="Acme Core Builder Plugin",
        version="1.0.0",
        api_version="1.6",
        capabilities=("rom_builder",),
    )

    def register_core(self, ctx: PluginContext) -> None:
        ctx.register_rom_builder(_CoreDemoBuilder())


class CoreRomBuilderFacadeTest(unittest.TestCase):
    def test_core_reexports_preserve_single_source_identity(self) -> None:
        self.assertEqual(PLUGIN_API_VERSION, "1.7")
        self.assertEqual(sdk.__version__, "1.7.0")
        for host_obj, sdk_obj in (
            (RomBuilderProvider, sdk.RomBuilderProvider),
            (RomBuilderRegistry, sdk.RomBuilderRegistry),
            (RomVehicleMetadata, sdk.RomVehicleMetadata),
            (RomFactoryConfigFlag, sdk.RomFactoryConfigFlag),
            (ApiRomBuilderProvider, sdk.RomBuilderProvider),
            (ApiRomBuilderRegistry, sdk.RomBuilderRegistry),
            (ApiRomVehicleMetadata, sdk.RomVehicleMetadata),
            (ApiRomFactoryConfigFlag, sdk.RomFactoryConfigFlag),
            (RomProvidersBuilderProvider, sdk.RomBuilderProvider),
            (RomProvidersBuilderRegistry, sdk.RomBuilderRegistry),
            (RomInitBuilderProvider, sdk.RomBuilderProvider),
            (RomInitBuilderRegistry, sdk.RomBuilderRegistry),
            (FlashWriteConstraints, sdk.FlashWriteConstraints),
            (ProtectedWriteWindow, sdk.ProtectedWriteWindow),
            (TypesFlashWriteConstraints, sdk.FlashWriteConstraints),
            (TypesProtectedWriteWindow, sdk.ProtectedWriteWindow),
        ):
            self.assertIs(host_obj, sdk_obj)

    def test_runtime_checkable_protocols_and_flash_constraint_hook(self) -> None:
        builder = _CoreDemoBuilder()
        self.assertIsInstance(builder, RomBuilderProvider)

        legacy = _LegacyFlashProvider()
        self.assertIsInstance(legacy, FlashProvider)
        self.assertFalse(hasattr(legacy, "evaluate_write_constraints"))

        aware = _ConstraintAwareFlashProvider()
        self.assertIsInstance(aware, FlashProvider)
        constraints = aware.evaluate_write_constraints(b"CALPATCH" + b"\x00" * 16)
        assert constraints is not None
        self.assertTrue(constraints.requires_full_write)
        self.assertTrue(constraints.blocks_cal_region((0x008200, 0x020000)))
        self.assertFalse(constraints.blocks_cal_region((0x020000, 0x040000)))

        report = FlashPreflightReport(
            passed=True,
            operation="write",
            checks=(FlashPreflightCheck(code="ok", passed=True, blocking=True, detail="ok"),),
            requires_full_write=constraints.requires_full_write,
            full_write_reason=constraints.full_write_reason,
            write_constraints=constraints,
        )
        self.assertTrue(report.requires_full_write)
        self.assertEqual(report.write_constraints, constraints)

        policy_default = FlashPolicy()
        self.assertFalse(policy_default.bind_supersession_in_token)
        policy_bound = FlashPolicy(bind_supersession_in_token=True)
        self.assertTrue(policy_bound.bind_supersession_in_token)

    def test_core_plugin_host_and_verify_contract_roundtrip(self) -> None:
        host = PluginHost()
        host.register_builtin(_CoreDemoPlugin())
        host.load_core()
        self.assertEqual(len(host.rom_builders.providers()), 1)

        img = b"\x11\x22\x33\x44"
        inspection = host.rom_builders.inspect(img)
        assert inspection is not None
        self.assertTrue(inspection.supported)
        self.assertEqual(inspection.provider_id, "acme.core_builder")

        plan = host.rom_builders.plan(
            "acme.core_builder",
            img,
            RomBuilderRequest(selected_features=("feat_alpha",)),
        )
        self.assertTrue(plan.valid)
        self.assertEqual(plan.effective_features, ("feat_alpha",))

        result = host.rom_builders.build(
            "acme.core_builder",
            img,
            RomBuilderRequest(selected_features=("feat_alpha",)),
        )
        self.assertEqual(result.rom_bytes, img + b"\xaa")
        self.assertEqual(result.suggested_filename, "TEST01_custom.bin")

        host.unload_plugin("acme.core_builder_plugin")
        self.assertEqual(host.rom_builders.providers(), ())

        # Verify through core facade nulz.plugins.verify_plugin_contract().
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "sample_builder_plugin"
            root.mkdir()
            (root / "plugin.toml").write_text(
                "[plugin]\n"
                'id = "acme.facade_builder"\n'
                'name = "Acme Facade Builder"\n'
                'version = "1.0.0"\n'
                'api_version = "1.6"\n'
                'entrypoint = "plugin:create_plugin"\n'
                'capabilities = ["rom_builder"]\n',
                encoding="utf-8",
            )
            (root / "plugin.py").write_text(
                "from nulz_studio_sdk import (\n"
                "    PluginManifest,\n"
                "    RomBuilderCapabilities,\n"
                "    RomBuilderInspection,\n"
                "    RomBuilderPlan,\n"
                "    RomBuilderResult,\n"
                ")\n"
                "class _Builder:\n"
                '    provider_id = "acme.facade_builder"\n'
                '    display_name = "Acme Facade Builder"\n'
                "    def capabilities(self):\n"
                "        return RomBuilderCapabilities()\n"
                "    def inspect(self, image, *, resolution=None, base_definition=None):\n"
                "        return RomBuilderInspection(\n"
                "            provider_id=self.provider_id, supported=False\n"
                "        )\n"
                "    def plan(self, image, request, *, resolution=None, base_definition=None):\n"
                "        return RomBuilderPlan(provider_id=self.provider_id, valid=False)\n"
                "    def build(\n"
                "        self, image, request, *, resolution=None, base_definition=None,\n"
                "        on_progress=None, is_cancelled=None,\n"
                "    ):\n"
                "        return RomBuilderResult(\n"
                "            provider_id=self.provider_id, rom_bytes=bytes(image)\n"
                "        )\n"
                "class _Plugin:\n"
                "    manifest = PluginManifest(\n"
                '        plugin_id="acme.facade_builder",\n'
                '        name="Acme Facade Builder",\n'
                '        version="1.0.0",\n'
                '        api_version="1.6",\n'
                '        capabilities=("rom_builder",),\n'
                "    )\n"
                "    def register_core(self, ctx):\n"
                "        ctx.register_rom_builder(_Builder())\n"
                "def create_plugin():\n"
                "    return _Plugin()\n",
                encoding="utf-8",
            )
            report = verify_plugin_contract(root)
            self.assertTrue(report.passed, [issue.message for issue in report.issues])
            self.assertEqual(report.warnings, ())


if __name__ == "__main__":
    unittest.main()
