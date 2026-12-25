"""Unit tests for brand.py, PluginHost, PluginManifest, public contracts, and UI registries."""

from __future__ import annotations

import sys
import tempfile
import unittest
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from unittest import mock

from nulz import (
    BUNDLE_IDENTIFIER,
    GITHUB_REPO,
    MCP_DASHBOARD_SERVER_NAME,
    PLUGIN_DIR_NAME,
    PLUGIN_ENTRYPOINT_GROUP,
    PRODUCT_NAME,
    PRODUCT_SHORT_NAME,
    PRODUCT_SLUG,
    brand,
)
from nulz.extensions import (
    MenuContribution,
    MenuItemSpec,
    StatusPillSpec,
)
from nulz.plugins import (
    PLUGIN_API_VERSION,
    AxisBindingRegistry,
    AxisBindingRule,
    PluginContext,
    PluginHost,
    PluginManifest,
    UiPluginContext,
    evaluate_scale_expression,
    is_api_compatible,
    parse_api_version,
)
from nulz.protocols.base import (
    ProtocolParameter,
    ProtocolSample,
)
from nulz.virtuals import VirtualParam
from tests._plugins_helpers import (
    _DummyFlashProvider,
    _DummyLiveTuningProvider,
    _DummyMcpExtension,
    _DummyPresetProvider,
    _DummyTransport,
    _MultiCapabilityPlugin,
)


class BrandAndApiVersionTests(unittest.TestCase):
    def test_brand_constants_are_owned_by_brand_module_and_reexported(self) -> None:
        self.assertEqual(PRODUCT_NAME, brand.PRODUCT_NAME)
        self.assertEqual(PRODUCT_SHORT_NAME, brand.PRODUCT_SHORT_NAME)
        self.assertEqual(PRODUCT_SLUG, brand.PRODUCT_SLUG)
        self.assertEqual(GITHUB_REPO, brand.GITHUB_REPO)
        self.assertEqual(BUNDLE_IDENTIFIER, brand.BUNDLE_IDENTIFIER)
        self.assertEqual(PLUGIN_ENTRYPOINT_GROUP, brand.PLUGIN_ENTRYPOINT_GROUP)
        self.assertEqual(PLUGIN_DIR_NAME, brand.PLUGIN_DIR_NAME)
        self.assertEqual(MCP_DASHBOARD_SERVER_NAME, brand.MCP_DASHBOARD_SERVER_NAME)

    def test_api_version_parsing_and_compatibility(self) -> None:
        self.assertEqual(parse_api_version("1.0"), (1, 0))
        self.assertTrue(is_api_compatible("1.0", "1.0"))
        self.assertTrue(is_api_compatible("1.0", "1.3"))
        self.assertFalse(is_api_compatible("1.4", "1.3"))
        self.assertFalse(is_api_compatible("2.0", "1.9"))
        for bad in ("", "1", "01.0", "1.0.0", "v1.0"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_api_version(bad)

    def test_declarative_scale_expression_and_axis_binding_registry(self) -> None:
        self.assertAlmostEqual(evaluate_scale_expression("100 / 256"), 100.0 / 256.0)
        self.assertAlmostEqual(evaluate_scale_expression("x * 100 / 65536", 65536.0), 100.0)
        for bad in ("__import__('os')", "1 / 0", "y + 1", "abs(x)", ""):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                evaluate_scale_expression(bad)

        @dataclass
        class _FakeScaling:
            units: str

        @dataclass
        class _FakeAxis:
            scaling: _FakeScaling

        reg = AxisBindingRegistry(
            (
                AxisBindingRule(
                    rule_id="qh0.qty.raw",
                    channel_key="alpha_n_flow",
                    units_all=("qh0 flow quantity",),
                    scale_expr="1",
                    priority=20,
                ),
                AxisBindingRule(
                    rule_id="qh0.qty.pct",
                    channel_key="alpha_n_flow",
                    units_all=("qh0 flow quantity", "%"),
                    scale_expr="100 / 256",
                    priority=10,
                ),
            )
        )
        ch, scale = reg.resolve(_FakeAxis(_FakeScaling("QH0 Flow Quantity (%)")))
        self.assertEqual(ch, "alpha_n_flow")
        self.assertAlmostEqual(scale, 100.0 / 256.0)
        ch2, scale2 = reg.resolve(_FakeAxis(_FakeScaling("QH0 Flow Quantity")))
        self.assertEqual(ch2, "alpha_n_flow")
        self.assertAlmostEqual(scale2, 1.0)

    def test_runtime_checkable_plugin_and_provider_protocols(self) -> None:
        from nulz.plugins import (
            CanFrameDecoderProvider,
            ChecksumProvider,
            FlashProvider,
            LiveTuningProvider,
            RomFormatProvider,
            WorkbenchPlugin,
        )
        from nulz.rom.checksums import Subaru32BitDensoChecksumProvider
        from nulz.rom.providers import RomRaiderXmlProvider

        class _TypedCanDecoder:
            decoder_id = "typed.can"
            display_name = "Typed CAN Decoder"

            def decode_frame(
                self,
                can_id: int,
                data: bytes,
                *,
                is_extended_id: bool = False,
                timestamp: float = 0.0,
            ) -> dict[str, float] | None:
                del can_id, data, is_extended_id, timestamp
                return None

        plugin: WorkbenchPlugin = _MultiCapabilityPlugin()
        flasher: FlashProvider = _DummyFlashProvider()
        live_tuner: LiveTuningProvider = _DummyLiveTuningProvider()
        decoder: CanFrameDecoderProvider = _TypedCanDecoder()
        checksum: ChecksumProvider = Subaru32BitDensoChecksumProvider()
        rom_fmt: RomFormatProvider = RomRaiderXmlProvider()

        self.assertIsInstance(plugin, WorkbenchPlugin)
        self.assertIsInstance(flasher, FlashProvider)
        self.assertIsInstance(live_tuner, LiveTuningProvider)
        self.assertIsInstance(decoder, CanFrameDecoderProvider)
        self.assertIsInstance(checksum, ChecksumProvider)
        self.assertIsInstance(rom_fmt, RomFormatProvider)

        sentinel = object()
        for protocol in (
            WorkbenchPlugin,
            FlashProvider,
            LiveTuningProvider,
            CanFrameDecoderProvider,
            ChecksumProvider,
            RomFormatProvider,
        ):
            self.assertNotIsInstance(sentinel, protocol)


class PluginHostTests(unittest.TestCase):
    def test_multi_capability_builtin_core_ui_and_unload(self) -> None:
        host = PluginHost()
        plugin = _MultiCapabilityPlugin()
        host.register_builtin(plugin)
        records = host.load_core(include_entry_points=False)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].state, "loaded")
        self.assertEqual(host.loaded_plugin_ids(), ("acme.ecu",))
        self.assertEqual(host.transports.get("dummy-can").display_name, "Dummy CAN")
        self.assertEqual(host.protocols.get("dummy-proto").display_name, "Dummy Protocol")
        default_preset = host.presets.default_preset()
        assert default_preset is not None
        self.assertEqual(default_preset.id, "dummy-starter")
        self.assertIn("Overrev", host.event_rules.event_kinds())
        self.assertEqual(host.diagnostics.merged_dtc_descriptions()["P9999"], "Dummy Vendor Fault")
        self.assertEqual(host.mcp_extensions.system_prompt_fragments(), ("Dummy ECU context.",))
        self.assertIsNotNone(host.flash_providers.get("dummy-flash"))
        self.assertIsNotNone(host.live_tuning_providers.get("dummy-live"))
        self.assertFalse(host.status_pills.has("acme.pill"))

        # Split UI registration runs only when load_ui is called.
        sentinel_window = object()
        ui_records = host.load_ui(sentinel_window)
        self.assertEqual(len(ui_records), 1)
        self.assertTrue(ui_records[0].ui_loaded)
        self.assertIs(plugin.ui_window, sentinel_window)
        self.assertTrue(host.widgets.has("acme_gauge"))
        self.assertTrue(host.docks.has("acme_dock"))
        self.assertTrue(host.toolbar_items.has("acme.btn"))
        self.assertTrue(host.status_pills.has("acme.pill"))
        self.assertTrue(host.settings_sections.has("acme.cfg"))
        self.assertEqual(len(host.menus.items_for("acme")), 1)

        # Unload removes all core and UI capabilities owned by this plugin.
        self.assertTrue(host.unload_plugin("acme.ecu"))
        self.assertEqual(host.loaded_plugin_ids(), ())
        self.assertFalse(host.widgets.has("acme_gauge"))
        self.assertFalse(host.status_pills.has("acme.pill"))
        self.assertEqual(host.menus.items_for("acme"), ())
        with self.assertRaises(KeyError):
            host.transports.get("dummy-can")

    def test_failure_isolation_and_rollback_for_core_and_ui(self) -> None:
        class _BrokenCorePlugin:
            manifest = PluginManifest(plugin_id="broken.core", name="Broken Core", version="0.1.0")

            def register_core(self, ctx: PluginContext) -> None:
                ctx.register_transport(_DummyTransport())
                ctx.register_axis_binding(
                    AxisBindingRule("broken.rule", "rpm", units_all=("rpm",), scale_expr="1")
                )
                raise RuntimeError("boom in register_core")

        class _BrokenUiPlugin:
            manifest = PluginManifest(plugin_id="broken.ui", name="Broken UI", version="0.1.0")

            def register_core(self, ctx: PluginContext) -> None:
                ctx.register_preset(_DummyPresetProvider())

            def register_ui(self, ctx: UiPluginContext) -> None:
                ctx.register_status_pill(StatusPillSpec(pill_id="leaky.pill", label="Leak"))
                raise RuntimeError("boom in register_ui")

        host = PluginHost()
        host.register_builtin(_BrokenCorePlugin())
        host.register_builtin(_BrokenUiPlugin())
        host.load_core(include_entry_points=False)

        rec_core = host.status("broken.core")
        assert rec_core is not None
        self.assertEqual(rec_core.state, "failed")
        self.assertIn("boom in register_core", rec_core.error)
        # Partial core registrations were rolled back cleanly.
        self.assertEqual(host.transports.providers(), ())
        self.assertEqual(host.axis_bindings.all(), ())

        # Healthy sibling plugin still loaded cleanly.
        rec_ui = host.status("broken.ui")
        assert rec_ui is not None
        self.assertEqual(rec_ui.state, "loaded")
        self.assertIsNotNone(host.presets.get_preset("dummy-starter"))

        host.load_ui(object())
        rec_ui_after = host.status("broken.ui")
        assert rec_ui_after is not None
        self.assertEqual(rec_ui_after.state, "loaded")
        self.assertFalse(rec_ui_after.ui_loaded)
        self.assertIn("boom in register_ui", rec_ui_after.ui_error)
        # Partial UI registration was rolled back, core preset remained intact.
        self.assertFalse(host.status_pills.has("leaky.pill"))
        self.assertIsNotNone(host.presets.get_preset("dummy-starter"))

    def test_external_discovery_entry_points_dirs_zip_api_check_and_zip_slip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)

            # 1. Single .py module plugin.
            (pdir / "alpha_plugin.py").write_text(
                "from nulz.plugins import AxisBindingRule, PluginManifest\n"
                "class AlphaPlugin:\n"
                "    manifest = PluginManifest(\n"
                "        plugin_id='ext.alpha', name='Alpha', version='0.1.0'\n"
                "    )\n"
                "    def register_core(self, ctx):\n"
                "        ctx.register_axis_binding(\n"
                "            AxisBindingRule('alpha.r', 'rpm', units_all=('rpm',))\n"
                "        )\n"
                "def create_plugin():\n"
                "    return AlphaPlugin()\n",
                encoding="utf-8",
            )

            # 2. Directory package with plugin.toml.
            beta_dir = pdir / "beta_pkg"
            beta_dir.mkdir()
            (beta_dir / "plugin.toml").write_text(
                "[plugin]\n"
                "id = 'ext.beta'\n"
                "name = 'Beta'\n"
                "version = '0.2.0'\n"
                "api_version = '1.0'\n"
                "entrypoint = 'beta_mod:create_plugin'\n",
                encoding="utf-8",
            )
            (beta_dir / "beta_mod.py").write_text(
                "from nulz.plugins import AxisBindingRule, PluginManifest\n"
                "class BetaPlugin:\n"
                "    manifest = PluginManifest(\n"
                "        plugin_id='ext.beta', name='Beta', version='0.2.0'\n"
                "    )\n"
                "    def register_core(self, ctx):\n"
                "        ctx.register_axis_binding(\n"
                "            AxisBindingRule('beta.r', 'load', units_all=('load',))\n"
                "        )\n"
                "def create_plugin():\n"
                "    return BetaPlugin()\n",
                encoding="utf-8",
            )

            # 3. Directory package with incompatible api_version (must fail BEFORE executing code).
            incompat_dir = pdir / "future_pkg"
            incompat_dir.mkdir()
            (incompat_dir / "plugin.toml").write_text(
                "[plugin]\n"
                "id = 'ext.future'\n"
                "name = 'Future'\n"
                "version = '9.0.0'\n"
                "api_version = '2.0'\n"
                "entrypoint = 'explode:create_plugin'\n",
                encoding="utf-8",
            )
            (incompat_dir / "explode.py").write_text(
                "raise AssertionError('incompatible plugin code must never execute')\n",
                encoding="utf-8",
            )

            # 4. Valid .zip plugin pack.
            good_zip = pdir / "gamma_pack.zip"
            with zipfile.ZipFile(good_zip, "w") as zf:
                zf.writestr(
                    "plugin.toml",
                    "[plugin]\n"
                    "id = 'ext.gamma'\n"
                    "name = 'Gamma Zip'\n"
                    "version = '0.3.0'\n"
                    "api_version = '1.0'\n"
                    "entrypoint = 'gamma_mod:create_plugin'\n",
                )
                zf.writestr(
                    "gamma_mod.py",
                    "from nulz.plugins import AxisBindingRule, PluginManifest\n"
                    "class GammaPlugin:\n"
                    "    manifest = PluginManifest(\n"
                    "        plugin_id='ext.gamma', name='Gamma', version='0.3.0'\n"
                    "    )\n"
                    "    def register_core(self, ctx):\n"
                    "        ctx.register_axis_binding(\n"
                    "            AxisBindingRule('gamma.r', 'afr', units_all=('afr',))\n"
                    "        )\n"
                    "def create_plugin():\n"
                    "    return GammaPlugin()\n",
                )

            # 5. Unsafe .zip with path traversal must be rejected.
            bad_zip = pdir / "evil_pack.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("../escape.py", "x = 1\n")
                zf.writestr(
                    "plugin.toml",
                    "[plugin]\nid='ext.evil'\nname='Evil'\nversion='1.0'\nentrypoint='x:y'\n",
                )

            # 6. Package directory with __init__.py (no plugin.toml).
            init_dir = pdir / "delta_pkg"
            init_dir.mkdir()
            (init_dir / "__init__.py").write_text(
                "from nulz.plugins import AxisBindingRule, PluginManifest\n"
                "class DeltaPlugin:\n"
                "    manifest = PluginManifest(\n"
                "        plugin_id='ext.delta', name='Delta', version='0.4.0'\n"
                "    )\n"
                "    def register_core(self, ctx):\n"
                "        ctx.register_axis_binding(\n"
                "            AxisBindingRule('delta.r', 'iat', units_all=('iat',))\n"
                "        )\n"
                "PLUGIN = DeltaPlugin()\n",
                encoding="utf-8",
            )

            # 7. Mocked importlib.metadata entry point.
            class _EpPlugin:
                manifest = PluginManifest(plugin_id="ext.ep", name="EP", version="1.0.0")

                def register_core(self, ctx: PluginContext) -> None:
                    ctx.register_axis_binding(AxisBindingRule("ep.r", "ect", units_all=("ect",)))

            fake_ep = mock.Mock()
            fake_ep.name = "ep_plugin"
            fake_ep.value = "pkg:ep"
            fake_ep.load.return_value = _EpPlugin

            host = PluginHost()
            with mock.patch("importlib.metadata.entry_points", return_value=[fake_ep]):
                host.load_core(
                    include_entry_points=True,
                    plugin_dirs=(pdir,),
                    disabled_ids=("ext.delta",),
                )

            self.assertEqual(
                set(host.loaded_plugin_ids()),
                {"ext.alpha", "ext.beta", "ext.gamma", "ext.ep"},
            )
            future_status = host.status("ext.future")
            delta_status = host.status("ext.delta")
            assert future_status is not None
            assert delta_status is not None
            self.assertEqual(future_status.state, "incompatible")
            self.assertEqual(delta_status.state, "disabled")
            evil_status = host.status("zip:evil_pack")
            assert evil_status is not None
            self.assertEqual(evil_status.state, "failed")
            self.assertIn("traversal", evil_status.error.lower())
            # Toolkit-free guarantee: importing/running PluginHost does not require PySide6.
            self.assertNotIn("PySide6.QtWidgets", sys.modules)

    def test_builtin_plugin_host_defaults_and_universal_subsystems(self) -> None:
        import nulz_studio_sdk as nulz_sdk

        from nulz import channels
        from nulz.agent.system_prompt import BASE_SYSTEM_PROMPT, build_system_prompt
        from nulz.events import EventDetector
        from nulz.plugins import (
            BuiltinCorePlugin,
            DbcCanPlugin,
            SubaruPlugin,
            UdsFlashPlugin,
            create_plugin_host,
        )
        from nulz.rom.defs import AxisDef, ScalingDef
        from nulz.rom.tracker import _infer_axis_binding

        # Default host loads BuiltinCorePlugin, DbcCanPlugin, UdsFlashPlugin; Subaru stays off.
        host = create_plugin_host(include_entry_points=False)
        self.assertEqual(
            host.loaded_plugin_ids(),
            ("core.workbench", "dbc_can", "uds_flash"),
        )
        self.assertIsInstance(host.get_plugin("core.workbench"), BuiltinCorePlugin)
        self.assertIsInstance(host.get_plugin("dbc_can"), DbcCanPlugin)
        self.assertIsInstance(host.get_plugin("uds_flash"), UdsFlashPlugin)
        self.assertIsNone(host.get_plugin("subaru"))
        subaru_rec = host.status("subaru")
        assert subaru_rec is not None
        self.assertEqual(subaru_rec.state, "disabled")
        self.assertFalse(SubaruPlugin.manifest.default_enabled)

        # Default host has zero vendor-specific event rules, axis bindings, or prompt fragments.
        self.assertEqual(host.event_rules.event_kinds(), ("Manual",))
        self.assertEqual(EventDetector(rule_registry=host.event_rules).rules, ())
        custom_axis = AxisDef(
            kind="rom",
            name="FLOW",
            address=0,
            storage_type="uint16",
            endian="big",
            length=4,
            scaling=ScalingDef(units="Custom Flow (%)", expression="x", to_raw="x", format="0.0"),
            static_values=None,
            channel_key=None,
        )
        self.assertEqual(
            _infer_axis_binding(custom_axis, axis_bindings=host.axis_bindings),
            (None, 1.0),
        )
        neutral_prompt = build_system_prompt(
            prompt_fragments=host.mcp_extensions.system_prompt_fragments()
        )
        self.assertNotIn("Hitachi", BASE_SYSTEM_PROMPT)
        self.assertIn("nulz", neutral_prompt.lower())

        # Protocol-agnostic ChannelCatalog builds purely from ProtocolParameter descriptors.
        proto_cat = channels.ChannelCatalog.from_protocol_parameters(
            (
                ProtocolParameter(key="obd:rpm", param_id="010C", label="Engine Speed", unit="RPM"),
                ProtocolParameter(key="obd:ect", param_id="0105", label="Coolant", unit="degC"),
            ),
            aliases={"obd:rpm": "rpm_live"},
            descriptions={"obd:rpm": "OBD-II RPM"},
        )
        self.assertEqual(len(proto_cat), 2)
        self.assertEqual(proto_cat.alias_for("obd:rpm"), "rpm_live")
        rpm_spec = proto_cat.get("obd:rpm")
        assert rpm_spec is not None
        self.assertEqual(rpm_spec.description, "OBD-II RPM")

        # create_plugin_host(include_entry_points=True) discovers entry point plugins cleanly.
        class _FakeEntryPointPlugin:
            manifest = PluginManifest(
                plugin_id="ext.entry_point_demo",
                name="Entry Point Demo",
                version="1.0.0",
                api_version=PLUGIN_API_VERSION,
                capabilities=("axis_binding", "mcp_extension"),
            )

            def register_core(self, ctx: PluginContext) -> None:
                ctx.register_axis_binding(
                    AxisBindingRule(
                        rule_id="ext.flow.pct",
                        channel_key="alpha_n_flow",
                        units_all=("custom flow", "%"),
                        scale_expr="100 / 256",
                    )
                )
                ctx.register_mcp_extension(_DummyMcpExtension())

        fake_ep = mock.Mock()
        fake_ep.name = "entry_point_demo"
        fake_ep.value = "ext_pkg:create_plugin"
        fake_ep.load.return_value = _FakeEntryPointPlugin
        with mock.patch("importlib.metadata.entry_points", return_value=[fake_ep]):
            ep_host = create_plugin_host(include_entry_points=True)
        self.assertIn("ext.entry_point_demo", ep_host.loaded_plugin_ids())
        ch, scale = _infer_axis_binding(custom_axis, axis_bindings=ep_host.axis_bindings)
        self.assertEqual(ch, "alpha_n_flow")
        self.assertAlmostEqual(scale, 100.0 / 256.0)
        ep_prompt = build_system_prompt(
            prompt_fragments=ep_host.mcp_extensions.system_prompt_fragments()
        )
        self.assertIn("Dummy ECU context.", ep_prompt)

        # Public nulz_studio_sdk facade exports key contracts without importing PySide6.
        for export_name in (
            "PLUGIN_API_VERSION",
            "PluginManifest",
            "PluginContext",
            "UiPluginContext",
            "PluginHost",
            "CanFrameDecoderRegistry",
            "LogParamAliasRegistry",
            "DynoPresetRegistry",
            "VehicleDynoProfile",
            "verify_plugin_contract",
        ):
            self.assertTrue(
                hasattr(nulz_sdk, export_name), msg=f"missing nulz_studio_sdk.{export_name}"
            )
        self.assertNotIn("PySide6.QtWidgets", sys.modules)

    def test_v1_registries_per_plugin_settings_and_ui_promoted_hooks(self) -> None:
        from nulz.plugins import (
            CanFrameDecoderRegistry,
            DynoPresetRegistry,
            LogParamAliasRegistry,
            VehicleDynoProfile,
        )
        from nulz.road_dyno import tire_diameter_mm_from_size

        # 1. CanFrameDecoderRegistry: priority ordering, can_handle_frame filtering, merge, reset.
        class _LowPriDecoder:
            decoder_id = "dec.low"
            display_name = "Low Priority"
            priority = 50

            def __init__(self) -> None:
                self.resets = 0

            def can_handle_frame(self, can_id: int, *, is_extended_id: bool = False) -> bool:
                del is_extended_id
                return can_id == 0x200

            def decode_frame(
                self,
                can_id: int,
                data: bytes,
                *,
                is_extended_id: bool = False,
                timestamp: float = 0.0,
            ):
                del can_id, is_extended_id, timestamp
                return {"rpm": float(data[0] * 100), "shared": 1.0}

            def reset(self) -> None:
                self.resets += 1

        class _HighPriDecoder:
            decoder_id = "dec.high"
            display_name = "High Priority"
            priority = 10

            def decode_frame(
                self,
                can_id: int,
                data: bytes,
                *,
                is_extended_id: bool = False,
                timestamp: float = 0.0,
            ):
                del is_extended_id, timestamp
                if can_id == 0x200:
                    return {"shared": 0.5, "tps": float(data[1])}
                return None

        dec_reg = CanFrameDecoderRegistry()
        low = _LowPriDecoder()
        high = _HighPriDecoder()
        dec_reg.register(low, replace=False)
        dec_reg.register(high, replace=False)
        self.assertEqual([p.decoder_id for p in dec_reg.providers()], ["dec.high", "dec.low"])
        merged = dec_reg.decode_frame(0x200, bytes([35, 42]))
        # dec.high runs first (priority 10); dec.low runs second (priority 50), overriding shared.
        self.assertEqual(merged["rpm"], 3500.0)
        self.assertEqual(merged["tps"], 42.0)
        self.assertEqual(merged["shared"], 1.0)
        self.assertEqual(dec_reg.decode_frame(0x300, bytes([1, 2])), {})
        dec_reg.reset_all()
        self.assertEqual(low.resets, 1)
        with self.assertRaises(ValueError):
            dec_reg.register(low, replace=False)

        # 2. LogParamAliasRegistry: case-insensitive lookup, atomic register_many, unregister.
        alias_reg = LogParamAliasRegistry()
        registered = alias_reg.register_many(
            {"P8": "engine_rpm", "P12": "coolant_temp_c"}, replace=False
        )
        self.assertEqual(registered, ("P8", "P12"))
        self.assertEqual(alias_reg.resolve("p8"), "engine_rpm")
        self.assertEqual(alias_reg.aliases_for("engine_rpm"), ("P8",))
        self.assertIn("P12", alias_reg)
        with self.assertRaises(ValueError):
            alias_reg.register_many({"P99": "afr", "p8": "collision"}, replace=False)
        # Atomic failure: P99 must not have been added.
        self.assertNotIn("P99", alias_reg)
        alias_reg.unregister("p8")
        self.assertIsNone(alias_reg.resolve("P8"))

        # 3. DynoPresetRegistry: validated VehicleDynoProfile storage and duplicate guard.
        dyno_reg = DynoPresetRegistry()
        prof = VehicleDynoProfile(
            name="Test Coupe 6MT",
            mass_kg=1480.0,
            cd=0.31,
            frontal_area_m2=2.10,
            crr=0.013,
            gear_ratio=1.35,
            final_drive=3.70,
            tire_diameter_mm=tire_diameter_mm_from_size(245, 40, 18),
            max_rpm=7200.0,
        )
        dyno_reg.register("test_coupe", prof, replace=False)
        self.assertIn("test_coupe", dyno_reg)
        self.assertEqual(dyno_reg.get("TEST_COUPE"), prof)
        self.assertEqual(dyno_reg.preset_ids(), ("test_coupe",))
        with self.assertRaises(ValueError):
            dyno_reg.register("test_coupe", prof, replace=False)

        # 4. PluginContext / UiPluginContext integration: registries, per-plugin settings store,
        #    and promoted UI hooks with full rollback on unload.
        backed_settings: dict[str, dict[str, object]] = {}

        class _MockWindow:
            def __init__(self) -> None:
                self.closed = False
                self.toolbars: dict[str, str] = {}
                self.status_bar_contributors: list[object] = []
                self.protocol_info_contributors: list[object] = []
                self.chrome_listeners: list[object] = []
                self.theme_listeners: list[object] = []
                self.menu_state_listeners: list[object] = []
                self.shutdown_listeners: list[object] = []
                self.service_overrides: list[dict[str, object]] = []
                self.service_undo_calls: int = 0
                self.raise_on_undo = False

            def ensure_plugin_toolbar(self, tid: str, title: str):
                self.toolbars[tid] = title
                return {"id": tid, "title": title}

            def remove_plugin_toolbar(self, tid: str) -> None:
                self.toolbars.pop(tid, None)

            def register_status_bar_contributor(self, fn) -> None:
                self.status_bar_contributors.append(fn)

            def unregister_status_bar_contributor(self, fn) -> None:
                if fn in self.status_bar_contributors:
                    self.status_bar_contributors.remove(fn)

            def register_protocol_info_contributor(self, fn) -> None:
                self.protocol_info_contributors.append(fn)

            def unregister_protocol_info_contributor(self, fn) -> None:
                if fn in self.protocol_info_contributors:
                    self.protocol_info_contributors.remove(fn)

            def register_chrome_sync_listener(self, fn) -> None:
                self.chrome_listeners.append(fn)

            def unregister_chrome_sync_listener(self, fn) -> None:
                if fn in self.chrome_listeners:
                    self.chrome_listeners.remove(fn)

            def register_theme_listener(self, fn) -> None:
                self.theme_listeners.append(fn)

            def unregister_theme_listener(self, fn) -> None:
                if fn in self.theme_listeners:
                    self.theme_listeners.remove(fn)

            def register_menu_state_listener(self, fn) -> None:
                self.menu_state_listeners.append(fn)

            def unregister_menu_state_listener(self, fn) -> None:
                if fn in self.menu_state_listeners:
                    self.menu_state_listeners.remove(fn)

            def register_shutdown_listener(self, fn) -> None:
                self.shutdown_listeners.append(fn)

            def unregister_shutdown_listener(self, fn) -> None:
                if fn in self.shutdown_listeners:
                    self.shutdown_listeners.remove(fn)

            def override_services(
                self,
                *,
                dialogs: object = None,
                plugin_catalog: object = None,
                updates: object = None,
            ):
                entry = {
                    "dialogs": dialogs,
                    "plugin_catalog": plugin_catalog,
                    "updates": updates,
                }
                self.service_overrides.append(entry)

                def _undo() -> None:
                    self.service_undo_calls += 1
                    if self.raise_on_undo:
                        raise RuntimeError("window already deleted")
                    if entry in self.service_overrides:
                        self.service_overrides.remove(entry)

                return _undo

        toolbar_factory_calls: list[object] = []
        cleanup_calls: list[str] = []
        fake_dialogs_svc = object()

        class _FullHooksPlugin:
            manifest = PluginManifest(
                plugin_id="acme.hooks",
                name="Acme Hooks",
                version="1.0.0",
                capabilities=("can_decoder", "preset"),
            )

            def register_core(self, ctx: PluginContext) -> None:
                ctx.register_can_decoder(_LowPriDecoder())
                ctx.register_logparam_aliases({"LP_RPM": "engine_rpm"})
                ctx.register_dyno_preset("acme_coupe", prof)
                ctx.set_plugin_settings({"sample_rate_hz": 50})
                assert ctx.get_plugin_settings() == {"sample_rate_hz": 50}

            def register_ui(self, ctx: UiPluginContext) -> None:
                assert ctx.get_plugin_settings() == {"sample_rate_hz": 50}
                ctx.set_plugin_settings({"sample_rate_hz": 100, "compact": True})
                ctx.register_toolbar("acme.tb", "Acme Tools", toolbar_factory_calls.append)
                ctx.register_status_bar_contributor("acme.sb", lambda: "ACME")
                ctx.register_protocol_info_contributor("acme.pi", lambda: "Proto OK")
                ctx.register_chrome_sync_listener(lambda: None)
                ctx.register_theme_listener(lambda _theme: None)
                ctx.register_menu_state_listener(lambda: None)
                ctx.register_shutdown_listener(lambda: None)
                ctx.override_services(dialogs=fake_dialogs_svc)
                ctx.add_cleanup(lambda: cleanup_calls.append("cleaned"))

        host = PluginHost()
        host.set_plugin_settings_store(
            lambda pid: backed_settings.get(pid, {}),
            lambda pid, data: backed_settings.__setitem__(pid, dict(data)),
        )
        host.register_builtin(_FullHooksPlugin())
        host.load_core(include_entry_points=False)
        self.assertIsNotNone(host.can_decoders.get("dec.low"))
        self.assertEqual(host.logparam_aliases.resolve("lp_rpm"), "engine_rpm")
        self.assertIn("acme_coupe", host.dyno_presets)
        self.assertEqual(backed_settings["acme.hooks"], {"sample_rate_hz": 50})

        win = _MockWindow()
        host.load_ui(win)
        self.assertEqual(backed_settings["acme.hooks"], {"sample_rate_hz": 100, "compact": True})
        self.assertEqual(len(toolbar_factory_calls), 1)
        self.assertIn("acme.tb", win.toolbars)
        self.assertEqual(len(win.status_bar_contributors), 1)
        self.assertEqual(len(win.protocol_info_contributors), 1)
        self.assertEqual(len(win.chrome_listeners), 1)
        self.assertEqual(len(win.theme_listeners), 1)
        self.assertEqual(len(win.menu_state_listeners), 1)
        self.assertEqual(len(win.shutdown_listeners), 1)
        self.assertEqual(
            win.service_overrides,
            [{"dialogs": fake_dialogs_svc, "plugin_catalog": None, "updates": None}],
        )

        # Unload cleans up every core registry and every promoted UI hook.
        self.assertTrue(host.unload_plugin("acme.hooks"))
        self.assertIsNone(host.can_decoders.get("dec.low"))
        self.assertIsNone(host.logparam_aliases.resolve("LP_RPM"))
        self.assertNotIn("acme_coupe", host.dyno_presets)
        self.assertEqual(win.toolbars, {})
        self.assertEqual(win.status_bar_contributors, [])
        self.assertEqual(win.protocol_info_contributors, [])
        self.assertEqual(win.chrome_listeners, [])
        self.assertEqual(win.theme_listeners, [])
        self.assertEqual(win.menu_state_listeners, [])
        self.assertEqual(win.shutdown_listeners, [])
        self.assertEqual(win.service_overrides, [])
        self.assertEqual(win.service_undo_calls, 1)
        self.assertEqual(cleanup_calls, ["cleaned"])

        # override_services skips undo when window.closed is True, is idempotent,
        # suppresses RuntimeError on destroyed windows, and degrades safely without hook.
        from nulz.plugins.host_context import _ScopedOwnership

        closed_win = _MockWindow()
        own_closed = _ScopedOwnership()
        ctx_closed = UiPluginContext(host, "acme.closed", closed_win, own_closed)
        undo_closed = ctx_closed.override_services(dialogs=fake_dialogs_svc)
        closed_win.closed = True
        undo_closed()
        undo_closed()
        own_closed.rollback()
        self.assertEqual(closed_win.service_undo_calls, 0)
        self.assertEqual(len(closed_win.service_overrides), 1)

        err_win = _MockWindow()
        err_win.raise_on_undo = True
        own_err = _ScopedOwnership()
        ctx_err = UiPluginContext(host, "acme.err", err_win, own_err)
        undo_err = ctx_err.override_services(dialogs=fake_dialogs_svc)
        undo_err()
        undo_err()
        self.assertEqual(err_win.service_undo_calls, 1)
        own_err.rollback()

        with self.assertRaises(TypeError):
            ctx_err.register_shutdown_listener(cast("Any", "not-callable"))

        plain_ctx = UiPluginContext(host, "acme.plain", object(), _ScopedOwnership())
        plain_undo = plain_ctx.override_services(dialogs=fake_dialogs_svc)
        plain_undo()

    def test_round1_review_invariants_atomicity_idempotency_and_zip_packages(self) -> None:
        from nulz.extensions import MenuRegistry
        from nulz.plugins import (
            AxisBindingRegistry,
            AxisBindingRule,
            PluginHost,
            PluginManifest,
            create_plugin_host,
            evaluate_scale_expression,
        )
        from nulz.rom.checksums import ChecksumRegistry
        from nulz.rom.defs import AxisDef, ScalingDef

        # 1. MenuRegistry.register() is atomic on duplicate item_id.
        mreg = MenuRegistry()
        with self.assertRaises(ValueError):
            mreg.register(
                MenuContribution(
                    menu_id="plugin.atomic",
                    title="Atomic",
                    items=(
                        MenuItemSpec(item_id="a", label="A"),
                        MenuItemSpec(item_id="a", label="A dup"),
                    ),
                )
            )
        self.assertEqual(mreg.menus(), ())

        # 2. ChecksumRegistry.register(..., replace=False) raises on duplicate.
        class _DupChecksum:
            provider_id = "test.dup_checksum"
            display_name = "Dup"
            aliases: tuple[str, ...] = ()

            def can_handle(self, definition) -> bool:
                return False

            def verify(self, image: bytes | bytearray, definition):
                del image, definition
                raise NotImplementedError

            def recalculate(self, image: bytes | bytearray, definition) -> bytes:
                del definition
                return bytes(image)

        creg = ChecksumRegistry()
        creg.register(_DupChecksum(), replace=False)
        with self.assertRaises(ValueError):
            creg.register(_DupChecksum(), replace=False)

        # 3. Scale expression length guard + affine AxisBindingRule safety.
        with self.assertRaises(ValueError):
            evaluate_scale_expression("1+" * 200 + "1")
        affine_rule = AxisBindingRule(
            rule_id="test.affine",
            channel_key="map_kpa",
            units_all=("kpa",),
            scale_expr="x * 0.5 + 10",
        )
        self.assertAlmostEqual(affine_rule.apply(20.0), 20.0)
        with self.assertRaises(ValueError):
            affine_rule.scale_factor()
        areg = AxisBindingRegistry((affine_rule,))
        ax = AxisDef(
            kind="rom",
            name="MAP",
            address=0,
            storage_type="uint16",
            endian="big",
            length=4,
            scaling=ScalingDef(units="kPa", expression="x", to_raw="x", format="0.0"),
            static_values=None,
            channel_key=None,
        )
        self.assertIs(areg.resolve_rule(ax), affine_rule)
        with self.assertRaises(ValueError):
            areg.resolve(ax)

        # 4. load_core() and load_ui() are idempotent on repeated calls.
        ui_calls = 0

        class _IdemPlugin:
            manifest = PluginManifest(
                plugin_id="test.idempotent",
                name="Idem",
                version="1.0.0",
            )

            def register_core(self, ctx: PluginContext) -> None:
                del ctx

            def register_ui(self, ctx: UiPluginContext) -> None:
                nonlocal ui_calls
                ui_calls += 1
                ctx.register_menu(
                    MenuContribution(
                        menu_id="tools",
                        title="Tools",
                        items=(MenuItemSpec(item_id="idem.act", label="Idem"),),
                    )
                )

        host = create_plugin_host(include_entry_points=False)
        host.register_builtin(_IdemPlugin())
        host.load_core(include_entry_points=False)
        host.load_core(include_entry_points=False)
        failed = [rec for rec in host.statuses() if rec.state == "failed"]
        self.assertEqual(failed, [])
        host.load_ui(window=object())
        host.load_ui(window=object())
        self.assertEqual(ui_calls, 1)
        st = host.status("test.idempotent")
        assert st is not None
        self.assertTrue(st.ui_loaded)
        self.assertEqual(st.ui_error, "")

        # 5. Dotted package entrypoints with relative imports in dir + zip,
        #    plugin.toml id mismatch, and zip symlink rejection.
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)

            # 5a. Dotted directory package with relative import.
            d_pkg = pdir / "dir_dotted"
            (d_pkg / "mypkg").mkdir(parents=True)
            (d_pkg / "plugin.toml").write_text(
                '[plugin]\nid = "ext.dir_dotted"\nname = "Dir Dotted"\n'
                'version = "1.0.0"\napi_version = "1.0"\n'
                'entrypoint = "mypkg.sub:create_plugin"\n',
                encoding="utf-8",
            )
            (d_pkg / "mypkg" / "__init__.py").write_text(
                'RULE_ID = "ext.dir_dotted.rule"\n', encoding="utf-8"
            )
            (d_pkg / "mypkg" / "sub.py").write_text(
                "from . import RULE_ID\n"
                "from nulz.plugins import AxisBindingRule, PluginManifest\n"
                "class _P:\n"
                "    manifest = PluginManifest(\n"
                "        plugin_id='ext.dir_dotted', name='Dir Dotted', version='1.0.0'\n"
                "    )\n"
                "    def register_core(self, ctx):\n"
                "        ctx.register_axis_binding(\n"
                "            AxisBindingRule(\n"
                "                rule_id=RULE_ID, channel_key='rpm', units_all=('rpm',)\n"
                "            )\n"
                "        )\n"
                "def create_plugin():\n"
                "    return _P()\n",
                encoding="utf-8",
            )

            # 5b. Dotted zip package with relative import.
            zp_dotted = pdir / "zip_dotted.zip"
            with zipfile.ZipFile(zp_dotted, "w") as zf:
                zf.writestr(
                    "plugin.toml",
                    '[plugin]\nid = "ext.zip_dotted"\nname = "Zip Dotted"\n'
                    'version = "1.0.0"\napi_version = "1.0"\n'
                    'entrypoint = "zpkg.sub:create_plugin"\n',
                )
                zf.writestr("zpkg/__init__.py", 'RULE_ID = "ext.zip_dotted.rule"\n')
                zf.writestr(
                    "zpkg/sub.py",
                    "from . import RULE_ID\n"
                    "from nulz.plugins import AxisBindingRule, PluginManifest\n"
                    "class _P:\n"
                    "    manifest = PluginManifest(\n"
                    "        plugin_id='ext.zip_dotted', name='Zip Dotted', version='1.0.0'\n"
                    "    )\n"
                    "    def register_core(self, ctx):\n"
                    "        ctx.register_axis_binding(\n"
                    "            AxisBindingRule(\n"
                    "                rule_id=RULE_ID, channel_key='ect', units_all=('ect',)\n"
                    "            )\n"
                    "        )\n"
                    "def create_plugin():\n"
                    "    return _P()\n",
                )

            # 5c. plugin.toml id mismatch with returned PluginManifest.
            d_mismatch = pdir / "dir_mismatch"
            d_mismatch.mkdir()
            (d_mismatch / "plugin.toml").write_text(
                '[plugin]\nid = "ext.declared"\nname = "Declared"\n'
                'version = "1.0.0"\napi_version = "1.0"\n'
                'entrypoint = "mod:create_plugin"\n',
                encoding="utf-8",
            )
            (d_mismatch / "mod.py").write_text(
                "from nulz.plugins import PluginManifest\n"
                "class _P:\n"
                "    manifest = PluginManifest(\n"
                "        plugin_id='ext.spoofed', name='Spoofed', version='1.0.0'\n"
                "    )\n"
                "    def register_core(self, ctx):\n"
                "        pass\n"
                "def create_plugin():\n"
                "    return _P()\n",
                encoding="utf-8",
            )

            # 5d. Zip archive containing a Unix symlink member.
            zp_symlink = pdir / "symlink_pack.zip"
            with zipfile.ZipFile(zp_symlink, "w") as zf:
                zi = zipfile.ZipInfo("link.py")
                zi.create_system = 3  # Unix
                zi.external_attr = 0o120777 << 16
                zf.writestr(zi, "/etc/passwd")
                zf.writestr(
                    "plugin.toml",
                    '[plugin]\nid = "ext.sym"\nname = "Sym"\nversion = "1.0.0"\n'
                    'api_version = "1.0"\nentrypoint = "link:create_plugin"\n',
                )

            ext_host = PluginHost()
            ext_host.load_core(include_entry_points=False, plugin_dirs=(pdir,))
            self.assertEqual(
                set(ext_host.loaded_plugin_ids()),
                {"ext.dir_dotted", "ext.zip_dotted"},
            )
            mismatch_st = ext_host.status("ext.declared")
            assert mismatch_st is not None
            self.assertEqual(mismatch_st.state, "failed")
            self.assertIn("does not match", mismatch_st.error)
            self.assertIsNone(ext_host.status("ext.spoofed"))
            sym_st = ext_host.status("zip:symlink_pack")
            assert sym_st is not None
            self.assertEqual(sym_st.state, "failed")
            self.assertIn("symlink", sym_st.error.lower())

    def test_round2_review_invariants_hex_nonlinear_dup_builtins_and_zip_siblings(self) -> None:
        from nulz.plugins import (
            AxisBindingRule,
            PluginHost,
            PluginManifest,
        )

        # 1. Hex constants containing 'x' are pure constants, not variable expressions;
        #    nonlinear x expressions are rejected by scale_factor() while apply() works.
        hex_rule = AxisBindingRule(
            rule_id="test.hex",
            channel_key="load",
            units_all=("load",),
            scale_expr="0x10 / 256",
        )
        self.assertAlmostEqual(hex_rule.scale_factor(), 16.0 / 256.0)
        self.assertAlmostEqual(hex_rule.apply(16.0), 1.0)

        quad_rule = AxisBindingRule(
            rule_id="test.quad",
            channel_key="load",
            units_all=("load",),
            scale_expr="x * x",
        )
        self.assertAlmostEqual(quad_rule.apply(3.0), 9.0)
        with self.assertRaises(ValueError):
            quad_rule.scale_factor()

        # 2. Two distinct built-in plugins sharing one plugin_id must fail as duplicates,
        #    while re-calling load_core() remains idempotent.
        class _DupA:
            manifest = PluginManifest(plugin_id="test.dup_builtin", name="A", version="1.0.0")

            def register_core(self, ctx: PluginContext) -> None:
                del ctx

        class _DupB:
            manifest = PluginManifest(plugin_id="test.dup_builtin", name="B", version="1.0.0")

            def register_core(self, ctx: PluginContext) -> None:
                del ctx

        h = PluginHost()
        h.register_builtin(_DupA())
        h.register_builtin(_DupB())
        h.load_core(include_entry_points=False)
        failed = [r for r in h.statuses() if r.state == "failed"]
        self.assertEqual(len(failed), 1)
        self.assertIn("duplicate plugin_id", failed[0].error)
        # Re-calling load_core() does not add more duplicate failures.
        h.load_core(include_entry_points=False)
        self.assertEqual(len([r for r in h.statuses() if r.state == "failed"]), 1)

        # 3. Flat zip plugin with sibling relative import + malformed entrypoint attr validation.
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            zp_flat = pdir / "flat_sibling.zip"
            with zipfile.ZipFile(zp_flat, "w") as zf:
                zf.writestr(
                    "plugin.toml",
                    '[plugin]\nid = "ext.zip_flat"\nname = "Flat"\n'
                    'version = "1.0.0"\napi_version = "1.0"\n'
                    'entrypoint = "entry:create_plugin"\n',
                )
                zf.writestr("helper.py", 'RULE_ID = "ext.zip_flat.rule"\n')
                zf.writestr(
                    "entry.py",
                    "from . import helper\n"
                    "from nulz.plugins import AxisBindingRule, PluginManifest\n"
                    "class _P:\n"
                    "    manifest = PluginManifest(\n"
                    "        plugin_id='ext.zip_flat', name='Flat', version='1.0.0'\n"
                    "    )\n"
                    "    def register_core(self, ctx):\n"
                    "        ctx.register_axis_binding(\n"
                    "            AxisBindingRule(\n"
                    "                rule_id=helper.RULE_ID,\n"
                    "                channel_key='rpm',\n"
                    "                units_all=('rpm',),\n"
                    "            )\n"
                    "        )\n"
                    "def create_plugin():\n"
                    "    return _P()\n",
                )

            bad_attr_dir = pdir / "bad_attr"
            bad_attr_dir.mkdir()
            (bad_attr_dir / "plugin.toml").write_text(
                '[plugin]\nid = "ext.bad_attr"\nname = "BadAttr"\n'
                'version = "1.0.0"\napi_version = "1.0"\n'
                'entrypoint = "mod:.broken"\n',
                encoding="utf-8",
            )
            (bad_attr_dir / "mod.py").write_text("x = 1\n", encoding="utf-8")

            eh = PluginHost()
            eh.load_core(include_entry_points=False, plugin_dirs=(pdir,))
            self.assertEqual(eh.loaded_plugin_ids(), ("ext.zip_flat",))
            bad_st = eh.status("ext.bad_attr")
            assert bad_st is not None
            self.assertEqual(bad_st.state, "failed")
            self.assertIn("invalid attribute", bad_st.error.lower())

    def test_round3_review_invariants_ast_linearity_sanitized_mod_name_and_origin_dups(
        self,
    ) -> None:
        from nulz.plugins import AxisBindingRule, PluginHost

        # 1. Structural AST linearity rejects higher-degree polynomials even when f(0..2) match.
        cubic = AxisBindingRule(
            rule_id="test.cubic",
            channel_key="load",
            units_all=("load",),
            scale_expr="x * (x - 1) * (x - 2) + 3 * x",
        )
        self.assertAlmostEqual(cubic.apply(3.0), 15.0)
        with self.assertRaises(ValueError):
            cubic.scale_factor()

        lin = AxisBindingRule(
            rule_id="test.linear",
            channel_key="load",
            units_all=("load",),
            scale_expr="x * 2.5",
        )
        self.assertAlmostEqual(lin.scale_factor(), 2.5)
        self.assertAlmostEqual(lin.apply(4.0), 10.0)

        # 2. Dotted/hyphenated package dir name sanitizes mod_name so relative imports succeed;
        #    same filename across two plugin_dirs with duplicate plugin_id still fails cleanly.
        with tempfile.TemporaryDirectory() as td:
            dir_a = Path(td) / "dir_a"
            dir_b = Path(td) / "dir_b"
            dotted_pkg = dir_a / "my-dotted.pkg"
            dotted_pkg.mkdir(parents=True)
            (dotted_pkg / "sub.py").write_text('RULE_ID = "ext.dotted.rule"\n', encoding="utf-8")
            (dotted_pkg / "__init__.py").write_text(
                "from . import sub\n"
                "from nulz.plugins import AxisBindingRule, PluginManifest\n"
                "class _P:\n"
                "    manifest = PluginManifest(\n"
                "        plugin_id='ext.dotted_name', name='Dotted', version='1.0.0'\n"
                "    )\n"
                "    def register_core(self, ctx):\n"
                "        ctx.register_axis_binding(\n"
                "            AxisBindingRule(\n"
                "                rule_id=sub.RULE_ID, channel_key='rpm', units_all=('rpm',)\n"
                "            )\n"
                "        )\n"
                "PLUGIN = _P()\n",
                encoding="utf-8",
            )

            same_src = (
                "from nulz.plugins import PluginManifest\n"
                "class _P:\n"
                "    manifest = PluginManifest(\n"
                "        plugin_id='ext.same_file', name='Same', version='1.0.0'\n"
                "    )\n"
                "    def register_core(self, ctx):\n"
                "        pass\n"
                "PLUGIN = _P()\n"
            )
            (dir_a / "same.py").write_text(same_src, encoding="utf-8")
            dir_b.mkdir(parents=True)
            (dir_b / "same.py").write_text(same_src, encoding="utf-8")

            host = PluginHost()
            host.load_core(include_entry_points=False, plugin_dirs=(dir_a,))
            self.assertEqual(set(host.loaded_plugin_ids()), {"ext.dotted_name", "ext.same_file"})
            # Re-discovering dir_a is idempotent (zero failures).
            host.load_core(include_entry_points=False, plugin_dirs=(dir_a,))
            self.assertEqual([r for r in host.statuses() if r.state == "failed"], [])
            # Discovering dir_b/same.py with same filename and plugin_id fails as duplicate.
            host.load_core(include_entry_points=False, plugin_dirs=(dir_b,))
            dups = [r for r in host.statuses() if r.state == "failed"]
            self.assertEqual(len(dups), 1)
            self.assertIn("duplicate plugin_id", dups[0].error)

    def test_neutral_controller_boot_protocols_checksums_and_cli_flags(self) -> None:
        from dataclasses import replace as _dc_replace

        from nulz import cli as dashboard_cli
        from nulz import settings as dashboard_settings
        from nulz.controller import DashboardController
        from nulz.model import FrameRecord, TelemetryModel
        from nulz.plugins import create_plugin_host
        from nulz.protocols.base import ProtocolParameter
        from nulz.rom.defs import ChecksumLayoutDef, RomDefinition, RomIdDef
        from nulz.rom.engine import RomSession
        from nulz.transport.base import ExternalChannelDef, ExternalSensorSample
        from nulz.workspace import neutral_default_workspace

        # 1. Default universal DashboardController boots cleanly with TelemetryModel,
        #    neutral workspace, and zero vendor assumptions.
        host = create_plugin_host(include_entry_points=False)
        self.assertIsNone(host.presets.default_preset())
        ctrl = DashboardController(plugin_host=host)
        try:
            self.assertIsInstance(ctrl.model, TelemetryModel)
            snap = ctrl.snapshot(1.0)
            self.assertEqual(snap.schema_text, "Protocol: universal")
            ws = dashboard_settings.effective_workspace(ctrl.settings, preset_registry=host.presets)
            self.assertGreaterEqual(len(ws.tabs), 1)
            self.assertEqual(ws.tabs[0].name, "Overview")
            self.assertEqual(neutral_default_workspace().virtuals, ())

            ctrl.new_model()
            self.assertIsInstance(ctrl.model, TelemetryModel)
            self.assertFalse(ctrl.model.ingest_frame(FrameRecord(0x180, b"\x00" * 8, 1.0, 1.0)))
            self.assertIsNone(ctrl.metric_value("rpm"))
            self.assertIsNone(ctrl.metric_value("vehicle_speed_kmh"))

            proto_param = ProtocolParameter(
                key="obd:rpm",
                param_id="010C",
                label="OBD RPM",
                group="OBD-II",
                unit="rpm",
                digits=0,
                logparam="Engine Speed",
            )
            self.assertTrue(
                ctrl.ingest_protocol_sample(
                    ProtocolSample(
                        protocol_id="obd2",
                        timestamp=2.0,
                        values={"obd:rpm": 3250.0},
                        logparam_values={"Engine Speed": 3250.0},
                    ),
                    channels=(proto_param,),
                    session_id="obd-1",
                    now=2.0,
                )
            )
            self.assertEqual(ctrl.metric_value("obd:rpm"), 3250.0)
            self.assertEqual(ctrl.model.numeric_values().get("obd:rpm"), 3250.0)
            obd_age = ctrl.model.field_age("obd:rpm", now=2.5)
            assert obd_age is not None
            self.assertAlmostEqual(obd_age, 0.5, places=3)

            ext_ch = ExternalChannelDef(
                key="ext:wb_afr", label="Wideband AFR", unit="AFR", digits=2
            )
            self.assertTrue(
                ctrl.ingest_external_sample(
                    ExternalSensorSample(
                        source_id="wb-1", timestamp=2.1, values={"ext:wb_afr": 12.8}
                    ),
                    channels=(ext_ch,),
                    sensor_id="wb-1",
                    now=2.1,
                )
            )
            self.assertEqual(ctrl.metric_value("ext:wb_afr"), 12.8)

            # Virtual parameter evaluation over protocol/external values works in universal mode.
            ws_with_fx = _dc_replace(
                neutral_default_workspace(),
                virtuals=(
                    VirtualParam(
                        id="double_afr",
                        name="2x AFR",
                        alias="double_afr",
                        formula="[ext:wb_afr] * 2",
                    ),
                ),
            )
            ctrl.store_settings(workspace=ws_with_fx)
            ctrl.sync_workspace_runtime()
            fx_val = ctrl.metric_value("fx:double_afr")
            assert isinstance(fx_val, (int, float))
            self.assertAlmostEqual(fx_val, 25.6, places=2)

            # Universal protocol publishing canonical rpm/vehicle_speed_kmh works via metric_value.
            self.assertTrue(
                ctrl.ingest_protocol_sample(
                    ProtocolSample(
                        protocol_id="obd2",
                        timestamp=2.2,
                        values={"rpm": 4100.0, "vehicle_speed_kmh": 88.5},
                    ),
                    now=2.2,
                )
            )
            self.assertEqual(ctrl.metric_value("rpm"), 4100.0)
            self.assertEqual(ctrl.metric_value("vehicle_speed_kmh"), 88.5)

            # Live demo starts cleanly in universal mode.
            self.assertTrue(ctrl.start_demo())
            ctrl.stop_source()
        finally:
            ctrl.close()

        # 2. RomSession respects PluginHost.checksums: empty on default host.
        fake_def = RomDefinition(
            rom_id=RomIdDef(
                xmlid="TEST_SYNTH", internal_id_address=0, internal_id_string="TEST", file_size=16
            ),
            tables=(),
            checksum_layout=ChecksumLayoutDef(
                key="test",
                rom_size=16,
                recalculation_order=(),
                sum16_domains=(),
                runtime32_domains=(),
            ),
        )
        neutral_rom = RomSession(fake_def, b"\x00" * 16, checksum_registry=host.checksums)
        self.assertIsNone(neutral_rom.checksum_provider)
        self.assertIsNone(neutral_rom.verify_checksums())

        # 3. CLI supports --disable-plugin, --enable-plugin, and --plugin-dir.
        custom_plugin_dir = Path(tempfile.gettempdir()) / "custom_plugins"
        plan = dashboard_cli.parse_cli(
            [
                "--no-auto-connect",
                "--no-log-file",
                "--disable-plugin",
                "dbc_can",
                "--enable-plugin",
                "subaru",
                "--plugin-dir",
                str(custom_plugin_dir),
            ]
        )
        self.assertIsInstance(plan, dashboard_cli.LaunchDashboard)
        assert isinstance(plan, dashboard_cli.LaunchDashboard)
        self.assertEqual(plan.disabled_plugins, ("dbc_can",))
        self.assertEqual(plan.enabled_plugins, ("subaru",))
        self.assertEqual(plan.plugin_dirs, (custom_plugin_dir,))

    def test_flash_provider_subclass_and_dataclass_assign_supported_ecus(self) -> None:
        from dataclasses import dataclass

        from nulz.plugins.api import FlashProvider, FlashResult

        class _InitFlasher(FlashProvider):
            provider_id = "ext.init_flasher"
            display_name = "Init Flasher"

            def __init__(self) -> None:
                self.supported_ecus: tuple[str, ...] = ("ECU-A",)

            def read_rom(self, connection: object, *, on_progress: object = None) -> bytes:
                del connection, on_progress
                return b""

            def write_rom(
                self,
                connection: object,
                image: bytes,
                *,
                confirmed: bool = False,
                on_progress: object = None,
            ) -> FlashResult:
                del connection, image, confirmed, on_progress
                return FlashResult(ok=True)

            def verify_rom(self, connection: object, image: bytes) -> FlashResult:
                del connection, image
                return FlashResult(ok=True)

        @dataclass
        class _DataclassFlasher(FlashProvider):
            provider_id: str = "ext.dc_flasher"
            display_name: str = "DC Flasher"
            supported_ecus: tuple[str, ...] = ("ECU-B",)

            def read_rom(self, connection: object, *, on_progress: object = None) -> bytes:
                del connection, on_progress
                return b""

            def write_rom(
                self,
                connection: object,
                image: bytes,
                *,
                confirmed: bool = False,
                on_progress: object = None,
            ) -> FlashResult:
                del connection, image, confirmed, on_progress
                return FlashResult(ok=True)

            def verify_rom(self, connection: object, image: bytes) -> FlashResult:
                del connection, image
                return FlashResult(ok=True)

        init_inst = _InitFlasher()  # ty: ignore[abstract-class-instantiation]
        dc_inst = _DataclassFlasher(supported_ecus=("ECU-C",))
        self.assertEqual(init_inst.supported_ecus, ("ECU-A",))
        self.assertEqual(dc_inst.supported_ecus, ("ECU-C",))
        self.assertIsInstance(init_inst, FlashProvider)
        self.assertIsInstance(dc_inst, FlashProvider)


if __name__ == "__main__":
    unittest.main()
