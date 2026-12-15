"""Unit tests for brand.py, PluginHost, PluginManifest, public contracts, and UI registries."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

from tools.can_dashboard import (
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
from tools.can_dashboard.events import EventRecord
from tools.can_dashboard.extensions import (
    DockSpec,
    MenuContribution,
    MenuItemSpec,
    SettingsSectionSpec,
    StatusPillSpec,
    ToolBarItemSpec,
    WidgetTypeSpec,
)
from tools.can_dashboard.plugins import (
    PLUGIN_API_VERSION,
    AxisBindingRegistry,
    AxisBindingRule,
    DiagnosticsExtensionProvider,
    EventRule,
    EventRuleProvider,
    FlashResult,
    McpExtensionProvider,
    PluginContext,
    PluginHost,
    PluginManifest,
    PresetProvider,
    UiPluginContext,
    evaluate_scale_expression,
    is_api_compatible,
    parse_api_version,
)
from tools.can_dashboard.protocols.base import (
    ProtocolCapabilities,
    ProtocolParameter,
    ProtocolProvider,
    ProtocolSample,
    ProtocolSession,
)
from tools.can_dashboard.transport.base import (
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportProvider,
)
from tools.can_dashboard.virtuals import VirtualParam
from tools.can_dashboard.workspace import SessionPreset, TabSpec, Workspace


class _DummyConn(TransportConnection):
    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False


class _DummyTransport(TransportProvider):
    provider_id = "dummy-can"
    display_name = "Dummy CAN"
    kind = "can"
    capabilities = TransportCapabilities(can_frames=True)

    def open(self, config: TransportConfig) -> TransportConnection:
        conn = _DummyConn(config)
        conn.open()
        return conn


class _DummySession(ProtocolSession):
    protocol_id = "dummy-proto"

    def available_parameters(self) -> tuple[ProtocolParameter, ...]:
        return (ProtocolParameter(key="dummy:rpm", param_id="1", label="RPM", unit="RPM"),)

    def poll_once(self, *, timeout_s: float = 1.0) -> ProtocolSample:
        del timeout_s
        return ProtocolSample(protocol_id=self.protocol_id, timestamp=0.0, values={"dummy:rpm": 1000.0})


class _DummyProtocol(ProtocolProvider):
    protocol_id = "dummy-proto"
    display_name = "Dummy Protocol"
    capabilities = ProtocolCapabilities(live_polling=True)

    def create_session(self, connection: TransportConnection, **options) -> ProtocolSession:
        del options
        return _DummySession(connection)


class _DummyEventRule(EventRule):
    rule_id = "dummy.overrev"
    event_kinds = ("Overrev",)

    def __init__(self) -> None:
        self._tripped = False

    def reset(self) -> None:
        self._tripped = False

    def observe(self, time_s: float, model) -> tuple[EventRecord, ...]:
        rpm = model.value("rpm")
        if isinstance(rpm, (int, float)) and rpm > 7000 and not self._tripped:
            self._tripped = True
            return (EventRecord(time=time_s, kind="Overrev", label="RPM > 7000", source="auto"),)
        return ()


class _DummyEventRuleProvider(EventRuleProvider):
    provider_id = "dummy-events"
    display_name = "Dummy Events"
    event_kinds = ("Overrev",)

    def create_rules(self) -> tuple[EventRule, ...]:
        return (_DummyEventRule(),)


class _DummyPresetProvider(PresetProvider):
    provider_id = "dummy-presets"
    display_name = "Dummy Presets"
    default_preset_id = "dummy-starter"

    def presets(self) -> tuple[SessionPreset, ...]:
        ws = Workspace(tabs=(TabSpec(id="tab-1", name="Main"),), active_tab_id="tab-1")
        return (SessionPreset(id="dummy-starter", name="Dummy Starter", workspace=ws),)

    def default_virtuals(self) -> tuple[VirtualParam, ...]:
        return (
            VirtualParam(
                id="vp-dummy",
                name="Dummy FX",
                alias="dummy_fx",
                formula="rpm / 1000",
                unit="krpm",
            ),
        )

    def channel_descriptions(self) -> dict[str, str]:
        return {"dummy:rpm": "Dummy engine speed."}

    def channel_aliases(self) -> dict[str, str]:
        return {"dummy:rpm": "drpm"}


class _DummyDiagnostics(DiagnosticsExtensionProvider):
    provider_id = "dummy-diag"
    display_name = "Dummy Diagnostics"

    def dtc_descriptions(self) -> dict[str, str]:
        return {"P9999": "Dummy Vendor Fault"}


class _DummyMcpExtension(McpExtensionProvider):
    extension_id = "dummy-mcp"
    display_name = "Dummy MCP"

    def __init__(self) -> None:
        self.registered = False

    def register_tools(self, registry, bridge) -> None:
        del registry, bridge
        self.registered = True

    def build_readonly_servers(self, agent_settings) -> dict[str, object]:
        del agent_settings
        return {"dummy_kb": object()}

    def system_prompt_fragment(self, agent_settings=None) -> str:
        del agent_settings
        return "Dummy ECU context."


class _DummyFlashProvider:
    provider_id = "dummy-flash"
    display_name = "Dummy Flash"
    supported_ecus = ("DUMMY-ECU",)

    def read_rom(self, connection, *, on_progress=None) -> bytes:
        del connection, on_progress
        return b"\x00" * 16

    def write_rom(self, connection, image: bytes, *, confirmed: bool = False, on_progress=None) -> FlashResult:
        del connection, on_progress
        return FlashResult(ok=confirmed, bytes_transferred=len(image))

    def verify_rom(self, connection, image: bytes) -> FlashResult:
        del connection
        return FlashResult(ok=True, bytes_transferred=len(image))


class _DummyLiveTuningProvider:
    provider_id = "dummy-live"
    display_name = "Dummy Live Tuning"
    supported_ecus = ("DUMMY-ECU",)
    supports_live_ram = True

    def read_live_table(self, connection, table_id: str) -> bytes:
        del connection, table_id
        return b"\x01\x02"

    def write_live_table(self, connection, table_id: str, payload: bytes, *, confirmed: bool = False) -> bool:
        del connection, table_id, payload
        return confirmed


class _MultiCapabilityPlugin:
    manifest = PluginManifest(
        plugin_id="acme.ecu",
        name="Acme ECU Suite",
        version="1.2.3",
        api_version=PLUGIN_API_VERSION,
        capabilities=("transport", "protocol", "presets", "events", "mcp", "ui"),
        builtin=True,
    )

    def __init__(self) -> None:
        self.ui_window = None

    def register_core(self, ctx: PluginContext) -> None:
        ctx.register_transport(_DummyTransport())
        ctx.register_protocol(_DummyProtocol())
        ctx.register_preset(_DummyPresetProvider())
        ctx.register_event_rule(_DummyEventRuleProvider())
        ctx.register_diagnostics(_DummyDiagnostics())
        ctx.register_mcp_extension(_DummyMcpExtension())
        ctx.register_axis_binding(
            AxisBindingRule(
                rule_id="acme.flow_pct",
                channel_key="acme_flow",
                units_all=("acme flow", "%"),
                scale_expr="100 / 256",
                priority=10,
            )
        )
        ctx.register_flash(_DummyFlashProvider())
        ctx.register_live_tuning(_DummyLiveTuningProvider())

    def register_ui(self, ctx: UiPluginContext) -> None:
        self.ui_window = ctx.window
        ctx.register_widget(
            WidgetTypeSpec(type_id="acme_gauge", label="Acme Gauge", category="custom")
        )
        ctx.register_dock(DockSpec(dock_id="acme_dock", title="Acme"))
        ctx.register_menu(
            MenuContribution(
                menu_id="acme",
                title="Acme",
                items=(MenuItemSpec(item_id="acme.open", label="Open Acme"),),
            )
        )
        ctx.register_toolbar_item(ToolBarItemSpec(item_id="acme.btn", label="Acme"))
        ctx.register_status_pill(StatusPillSpec(pill_id="acme.pill", label="ACME: OK"))
        ctx.register_settings_section(SettingsSectionSpec(section_id="acme.cfg", title="Acme"))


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
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_api_version(bad)

    def test_declarative_scale_expression_and_axis_binding_registry(self) -> None:
        self.assertAlmostEqual(evaluate_scale_expression("100 / 256"), 100.0 / 256.0)
        self.assertAlmostEqual(evaluate_scale_expression("x * 100 / 65536", 65536.0), 100.0)
        for bad in ("__import__('os')", "1 / 0", "y + 1", "abs(x)", ""):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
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
        self.assertEqual(host.presets.default_preset().id, "dummy-starter")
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
                "from tools.can_dashboard.plugins import AxisBindingRule, PluginManifest\n"
                "class AlphaPlugin:\n"
                "    manifest = PluginManifest(plugin_id='ext.alpha', name='Alpha', version='0.1.0')\n"
                "    def register_core(self, ctx):\n"
                "        ctx.register_axis_binding(AxisBindingRule('alpha.r', 'rpm', units_all=('rpm',)))\n"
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
                "from tools.can_dashboard.plugins import AxisBindingRule, PluginManifest\n"
                "class BetaPlugin:\n"
                "    manifest = PluginManifest(plugin_id='ext.beta', name='Beta', version='0.2.0')\n"
                "    def register_core(self, ctx):\n"
                "        ctx.register_axis_binding(AxisBindingRule('beta.r', 'load', units_all=('load',)))\n"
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
                    "from tools.can_dashboard.plugins import AxisBindingRule, PluginManifest\n"
                    "class GammaPlugin:\n"
                    "    manifest = PluginManifest(plugin_id='ext.gamma', name='Gamma', version='0.3.0')\n"
                    "    def register_core(self, ctx):\n"
                    "        ctx.register_axis_binding(AxisBindingRule('gamma.r', 'afr', units_all=('afr',)))\n"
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
                "from tools.can_dashboard.plugins import AxisBindingRule, PluginManifest\n"
                "class DeltaPlugin:\n"
                "    manifest = PluginManifest(plugin_id='ext.delta', name='Delta', version='0.4.0')\n"
                "    def register_core(self, ctx):\n"
                "        ctx.register_axis_binding(AxisBindingRule('delta.r', 'iat', units_all=('iat',)))\n"
                "PLUGIN = DeltaPlugin()\n",
                encoding="utf-8",
            )

            # 7. Mocked importlib.metadata entry point.
            class _EpPlugin:
                manifest = PluginManifest(plugin_id="ext.ep", name="EP", version="1.0.0")

                def register_core(self, ctx: PluginContext) -> None:
                    ctx.register_axis_binding(
                        AxisBindingRule("ep.r", "ect", units_all=("ect",))
                    )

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
            self.assertEqual(host.status("ext.future").state, "incompatible")
            self.assertEqual(host.status("ext.delta").state, "disabled")
            evil_status = host.status("zip:evil_pack")
            assert evil_status is not None
            self.assertEqual(evil_status.state, "failed")
            self.assertIn("traversal", evil_status.error.lower())
            # Toolkit-free guarantee: importing/running PluginHost does not require PySide6.
            self.assertNotIn("PySide6.QtWidgets", sys.modules)

    def test_neutral_vs_vq_builtin_plugin_host_generalizes_core_subsystems(self) -> None:
        from tools.can_dashboard import channels
        from tools.can_dashboard.agent.system_prompt import BASE_SYSTEM_PROMPT, build_system_prompt
        from tools.can_dashboard.events import EventDetector
        from tools.can_dashboard.plugins import create_plugin_host
        from tools.can_dashboard.rom.defs import AxisDef, ScalingDef
        from tools.can_dashboard.rom.tracker import _infer_axis_binding

        # Neutral host has zero VQ/Nissan/Hitachi assumptions.
        neutral = create_plugin_host(include_vq_defaults=False)
        self.assertEqual(neutral.loaded_plugin_ids(), ("core.workbench",))
        self.assertEqual(neutral.event_rules.event_kinds(), ("Manual",))
        self.assertEqual(EventDetector(rule_registry=neutral.event_rules).rules, ())
        qh0_axis = AxisDef(
            kind="rom",
            name="QH0",
            address=0,
            storage_type="uint16",
            endian="big",
            length=4,
            scaling=ScalingDef(units="QH0 Flow Quantity (%)", expression="x", to_raw="x", format="0.0"),
            static_values=None,
            channel_key=None,
        )
        self.assertEqual(
            _infer_axis_binding(qh0_axis, axis_bindings=neutral.axis_bindings),
            (None, 1.0),
        )
        neutral_prompt = build_system_prompt(
            prompt_fragments=neutral.mcp_extensions.system_prompt_fragments()
        )
        self.assertNotIn("Hitachi", BASE_SYSTEM_PROMPT)
        self.assertNotIn("VQ HR", neutral_prompt)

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
        self.assertEqual(proto_cat.get("obd:rpm").description, "OBD-II RPM")

        # VQ built-in host supplies QH0 rules, Knock/MAP/LC event rules, and VQ prompt fragment via public PluginContext.
        vq_host = create_plugin_host(include_vq_defaults=True)
        self.assertEqual(vq_host.loaded_plugin_ids(), ("core.workbench", "vq_hr.builtin"))
        ch, scale = _infer_axis_binding(qh0_axis, axis_bindings=vq_host.axis_bindings)
        self.assertEqual(ch, "alpha_n_flow")
        self.assertAlmostEqual(scale, 100.0 / 256.0)
        self.assertEqual(
            vq_host.event_rules.event_kinds(),
            ("Manual", "Knock", "MAP", "Launch Control"),
        )
        vq_prompt = build_system_prompt(
            prompt_fragments=vq_host.mcp_extensions.system_prompt_fragments()
        )
        self.assertIn("VQ HR", vq_prompt)
        self.assertIn("make preflash", vq_prompt)


if __name__ == "__main__":
    unittest.main()
