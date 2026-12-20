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

        # Neutral host has zero VQ/Nissan/Hitachi assumptions (only generic core + optional DBC/flashers).
        neutral = create_plugin_host(include_vq_defaults=False)
        self.assertEqual(
            neutral.loaded_plugin_ids(),
            ("core.workbench", "dbc_can", "hitachi_can_flash", "nissan_tcm_flash", "nisprog_flash", "uds_flash"),
        )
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
        self.assertEqual(
            vq_host.loaded_plugin_ids(),
            ("core.workbench", "vq_hr", "dbc_can", "hitachi_can_flash", "nissan_tcm_flash", "nisprog_flash", "uds_flash"),
        )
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

    def test_round1_review_invariants_atomicity_idempotency_and_zip_packages(self) -> None:
        from tools.can_dashboard.extensions import MenuContribution, MenuItemSpec, MenuRegistry
        from tools.can_dashboard.plugins import (
            AxisBindingRegistry,
            AxisBindingRule,
            PluginContext,
            PluginHost,
            PluginManifest,
            UiPluginContext,
            create_plugin_host,
            evaluate_scale_expression,
        )
        from tools.can_dashboard.rom.checksums import ChecksumRegistry
        from tools.can_dashboard.rom.defs import AxisDef, ScalingDef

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

            def can_handle(self, definition) -> bool:
                return False

            def verify(self, data: bytes, definition):
                raise NotImplementedError

            def recalculate(self, data: bytes, definition) -> bytes:
                return data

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

        host = create_plugin_host(include_vq_defaults=False)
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
                "from tools.can_dashboard.plugins import AxisBindingRule, PluginManifest\n"
                "class _P:\n"
                "    manifest = PluginManifest(plugin_id='ext.dir_dotted', name='Dir Dotted', version='1.0.0')\n"
                "    def register_core(self, ctx):\n"
                "        ctx.register_axis_binding(AxisBindingRule(rule_id=RULE_ID, channel_key='rpm', units_all=('rpm',)))\n"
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
                    "from tools.can_dashboard.plugins import AxisBindingRule, PluginManifest\n"
                    "class _P:\n"
                    "    manifest = PluginManifest(plugin_id='ext.zip_dotted', name='Zip Dotted', version='1.0.0')\n"
                    "    def register_core(self, ctx):\n"
                    "        ctx.register_axis_binding(AxisBindingRule(rule_id=RULE_ID, channel_key='ect', units_all=('ect',)))\n"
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
                "from tools.can_dashboard.plugins import PluginManifest\n"
                "class _P:\n"
                "    manifest = PluginManifest(plugin_id='ext.spoofed', name='Spoofed', version='1.0.0')\n"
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
                zi.external_attr = (0o120777 << 16)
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
        from tools.can_dashboard.plugins import (
            AxisBindingRule,
            PluginContext,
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
                    "from tools.can_dashboard.plugins import AxisBindingRule, PluginManifest\n"
                    "class _P:\n"
                    "    manifest = PluginManifest(plugin_id='ext.zip_flat', name='Flat', version='1.0.0')\n"
                    "    def register_core(self, ctx):\n"
                    "        ctx.register_axis_binding(AxisBindingRule(rule_id=helper.RULE_ID, channel_key='rpm', units_all=('rpm',)))\n"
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

    def test_round3_review_invariants_ast_linearity_sanitized_mod_name_and_origin_dups(self) -> None:
        from tools.can_dashboard.plugins import AxisBindingRule, PluginHost

        # 1. Structural AST linearity rejects higher-degree polynomials even if f(0)=0, f(1)=3, f(2)=6.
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
                "from tools.can_dashboard.plugins import AxisBindingRule, PluginManifest\n"
                "class _P:\n"
                "    manifest = PluginManifest(plugin_id='ext.dotted_name', name='Dotted', version='1.0.0')\n"
                "    def register_core(self, ctx):\n"
                "        ctx.register_axis_binding(AxisBindingRule(rule_id=sub.RULE_ID, channel_key='rpm', units_all=('rpm',)))\n"
                "PLUGIN = _P()\n",
                encoding="utf-8",
            )

            same_src = (
                "from tools.can_dashboard.plugins import PluginManifest\n"
                "class _P:\n"
                "    manifest = PluginManifest(plugin_id='ext.same_file', name='Same', version='1.0.0')\n"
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
            # Discovering dir_b/same.py with same filename and plugin_id from a different path fails as duplicate.
            host.load_core(include_entry_points=False, plugin_dirs=(dir_b,))
            dups = [r for r in host.statuses() if r.state == "failed"]
            self.assertEqual(len(dups), 1)
            self.assertIn("duplicate plugin_id", dups[0].error)

    def test_phase1b_vq_hr_plugin_data_pack_protocol_and_neutral_controller_boot(self) -> None:
        from tools.can_dashboard import cli as dashboard_cli
        from tools.can_dashboard import settings as dashboard_settings
        from tools.can_dashboard.controller import DashboardController
        from tools.can_dashboard.controller_types import NeutralTelemetryModel
        from tools.can_dashboard.plugins import (
            VQ_HR_PLUGIN_ID,
            VQ_HR_PLUGIN_VERSION,
            VqDataPack,
            VqHrPlugin,
            VqTelemetryV3Protocol,
            create_plugin_host,
            discover_default_data_pack,
            load_data_pack,
        )
        from tools.can_dashboard.rom.defs import ChecksumLayoutDef, RomDefinition, RomIdDef
        from tools.can_dashboard.rom.engine import RomSession

        # 1. Data-pack contract: repository default + external pack.toml + directory discovery.
        default_pack = discover_default_data_pack()
        self.assertTrue(default_pack.has_telemetry_schema)
        self.assertTrue(default_pack.has_watch_catalog)
        self.assertTrue(default_pack.has_rom_defs)

        with tempfile.TemporaryDirectory() as td:
            pack_dir = Path(td) / "custom_vq_pack"
            pack_dir.mkdir()
            (pack_dir / "schema.json").write_text("{}", encoding="utf-8")
            (pack_dir / "watch.json").write_text("{}", encoding="utf-8")
            (pack_dir / "pack.toml").write_text(
                '[pack]\nid = "ext.pack"\nversion = "2.1.0"\n'
                'telemetry_schema = "schema.json"\n'
                'watch_catalog = "watch.json"\n',
                encoding="utf-8",
            )
            loaded = load_data_pack(pack_dir)
            self.assertEqual(loaded.pack_id, "ext.pack")
            self.assertEqual(loaded.version, "2.1.0")
            self.assertTrue(loaded.has_telemetry_schema)
            self.assertTrue(loaded.has_watch_catalog)
            self.assertFalse(loaded.has_rom_defs)

        # 2. Standalone vq_hr plugin carries independent version and registers vq-telemetry-v3,
        #    presets (fixed builtin_presets), checksums, QH0 rules, events, and MCP extensions.
        vq_host = create_plugin_host(include_vq_defaults=True)
        vq_rec = vq_host.status(VQ_HR_PLUGIN_ID)
        assert vq_rec is not None and vq_rec.manifest is not None
        self.assertEqual(vq_rec.state, "loaded")
        self.assertEqual(vq_rec.manifest.version, VQ_HR_PLUGIN_VERSION)
        proto = vq_host.protocols.get("vq-telemetry-v3")
        self.assertIsInstance(proto, VqTelemetryV3Protocol)
        self.assertGreater(len(proto.supported_parameters()), 10)
        self.assertEqual(proto.control_can_id(0x6F0), 0x6FF)
        self.assertEqual(proto.watch_can_id(0x6F0), 0x6F9)
        self.assertIn(0x180, proto.stock_can_ids())
        presets_list = vq_host.presets.all_presets()
        self.assertEqual(len(presets_list), 1)
        self.assertEqual(presets_list[0].id, "vq-hr-standard")
        self.assertIsNotNone(vq_host.presets.default_preset())

        # 3. Neutral zero-VQ DashboardController boots cleanly with NeutralTelemetryModel,
        #    empty ChannelCatalog, neutral workspace, and no Hitachi checksum provider.
        neutral_host = create_plugin_host(include_vq_defaults=False)
        self.assertIsNone(neutral_host.get_plugin(VQ_HR_PLUGIN_ID))
        self.assertIsNone(neutral_host.presets.default_preset())
        ctrl = DashboardController(plugin_host=neutral_host)
        try:
            self.assertFalse(ctrl.has_vq_profile)
            self.assertIsInstance(ctrl.model, NeutralTelemetryModel)
            self.assertIsNone(ctrl.schema)
            self.assertIsNone(ctrl.watch_catalog)
            self.assertIsNotNone(ctrl.catalog)
            self.assertEqual(len(ctrl.catalog), 0)
            snap = ctrl.snapshot(1.0)
            self.assertEqual(snap.schema_text, "Protocol: neutral")
            ws = dashboard_settings.effective_workspace(
                ctrl.settings, preset_registry=neutral_host.presets
            )
            self.assertEqual(len(ws.tabs), 1)
            self.assertEqual(ws.tabs[0].name, "Overview")
            self.assertEqual(ws.virtuals, ())
        finally:
            ctrl.close()

        # 4. RomSession respects PluginHost.checksums: absent Hitachi provider in neutral mode,
        #    present when vq_hr plugin is loaded.
        fake_def = RomDefinition(
            rom_id=RomIdDef(xmlid="TEST_HITACHI", internal_id_address=0, internal_id_string="TEST", file_size=16),
            tables=(),
            checksum_layout=ChecksumLayoutDef(
                key="test",
                rom_size=16,
                recalculation_order=(),
                sum16_domains=(),
                runtime32_domains=(),
            ),
        )
        neutral_rom = RomSession(fake_def, b"\x00" * 16, checksum_registry=neutral_host.checksums)
        self.assertIsNone(neutral_rom.checksum_provider)
        self.assertIsNone(neutral_rom.verify_checksums())
        vq_rom = RomSession(fake_def, b"\x00" * 16, checksum_registry=vq_host.checksums)
        self.assertIsNotNone(vq_rom.checksum_provider)
        self.assertEqual(vq_rom.checksum_provider.provider_id, "hitachi-sh705x")

        # 5. CLI supports --disable-plugin, --plugin-dir, and --vq-data-pack.
        plan = dashboard_cli.parse_cli(
            [
                "--no-auto-connect",
                "--no-log-file",
                "--disable-plugin",
                "vq_hr",
                "--plugin-dir",
                "/tmp/custom_plugins",
            ]
        )
        self.assertIsInstance(plan, dashboard_cli.LaunchDashboard)
        assert isinstance(plan, dashboard_cli.LaunchDashboard)
        self.assertEqual(plan.disabled_plugins, ("vq_hr",))
        self.assertEqual(plan.plugin_dirs, (Path("/tmp/custom_plugins"),))

    def test_phase1b_review_round1_vq_protocol_and_neutral_runtime_fixes(self):
        from tools.can_dashboard.controller import DashboardController
        from tools.can_dashboard.controller_types import NeutralTelemetryModel
        from tools.can_dashboard.plugins import (
            VqTelemetryV3Protocol,
            create_plugin_host,
            load_data_pack,
        )
        from tools.can_dashboard.protocols.base import ProtocolParameter, ProtocolSample
        from tools.can_dashboard.transport.base import (
            ExternalChannelDef,
            ExternalSensorSample,
            TransportConfig,
            TransportConnection,
        )
        from tools.can_dashboard.virtuals import VirtualParam
        from tools.logs.telemetry_model import FrameRecord

        # 1. load_data_pack rejects non-string path fields in pack.toml.
        with tempfile.TemporaryDirectory() as td:
            pack_dir = Path(td) / "bad_pack"
            pack_dir.mkdir()
            (pack_dir / "pack.toml").write_text(
                '[pack]\nid = "bad"\nversion = "1.0"\ntelemetry_schema = 123\n',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_data_pack(pack_dir)

        # 2. VqTelemetryV3Session.read_ecu_info uses CalibrationRead + switch_to_next across
        #    OBD 09 04 NRC -> Nissan 21 10 NRC 0x80 -> 10 C0 -> 21 10 -> closes diag session.
        class _ScriptedCanConn(TransportConnection):
            def __init__(self, script):
                super().__init__(
                    TransportConfig(
                        provider_id="mock",
                        interface="mock",
                        channel="mock0",
                    )
                )
                self.sent: list[tuple[int, bytes]] = []
                self._rx: list[FrameRecord] = []
                self._script = script

            def open(self) -> None:
                self._open = True

            def close(self) -> None:
                self._open = False

            def send_frame(self, can_id: int, data: bytes, **kwargs) -> None:
                del kwargs
                self.sent.append((can_id, bytes(data)))
                for reply in self._script(can_id, bytes(data)):
                    self._rx.append(reply)

            def recv_frame(self, timeout_s: float = 0.0) -> FrameRecord | None:
                del timeout_s
                return self._rx.pop(0) if self._rx else None

        def _ecu_script(_cid: int, payload: bytes) -> list[FrameRecord]:
            if payload[:3] == b"\x02\x09\x04":
                # OBD 09 04 NRC 0x11 -> fallback to Nissan 21 10
                return [FrameRecord(0x7E8, bytes.fromhex("03 7F 09 11 00 00 00 00"), 0.0, 0.0)]
            if payload[:3] == b"\x02\x21\x10":
                if not hasattr(_ecu_script, "opened"):
                    # NRC 0x80 -> open 10 C0 diag session
                    return [FrameRecord(0x7E8, bytes.fromhex("03 7F 21 80 00 00 00 00"), 0.0, 0.0)]
                # Single-frame positive response 61 10 JK08A
                return [FrameRecord(0x7E8, bytes.fromhex("07 61 10 4A 4B 30 38 41"), 0.0, 0.0)]
            if payload[:3] == b"\x02\x10\xc0":
                _ecu_script.opened = True
                return [FrameRecord(0x7E8, bytes.fromhex("02 50 C0 00 00 00 00 00"), 0.0, 0.0)]
            return []

        proto = VqTelemetryV3Protocol()
        conn = _ScriptedCanConn(_ecu_script)
        sess = proto.create_session(conn)
        info = sess.read_ecu_info(timeout_s=0.5)
        self.assertEqual(info.cal_id, "JK08A")
        self.assertEqual(info.ecu_id, "JK08A")
        # Default session reset (10 81) must be transmitted when diag session was opened.
        self.assertTrue(any(p[:3] == b"\x02\x10\x81" for _cid, p in conn.sent))

        # 3. VqTelemetryV3Session.poll_once ingests real DemoGenerator frames via process_frame().
        demo = proto.create_demo_generator()
        poll_conn = _ScriptedCanConn(lambda _cid, _p: [])
        for tick in range(1, 10):
            for f in demo.group(tick, tick * 0.05):
                poll_conn._rx.append(
                    FrameRecord(f.arbitration_id, bytes(f.data), f.timestamp, f.timestamp)
                )
        poll_sess = proto.create_session(poll_conn)
        sample = None
        while poll_conn._rx:
            sample = poll_sess.poll_once(timeout_s=0.05)
        assert sample is not None
        self.assertTrue(poll_sess.model.schema_verified)
        self.assertGreater(len(sample.values), 10)

        # 4. Neutral DashboardController survives new_model, start_demo, live frames,
        #    protocol/external ingestion, virtuals, metric queries, and watch guards.
        neutral_host = create_plugin_host(include_vq_defaults=False)
        ctrl = DashboardController(plugin_host=neutral_host)
        try:
            ctrl.new_model(0x6F0)
            self.assertIsInstance(ctrl.model, NeutralTelemetryModel)
            self.assertFalse(ctrl.start_demo(0x6F0))
            self.assertIsNone(ctrl.model.process_frame(FrameRecord(0x180, b"\x00" * 8, 1.0, 1.0)))
            self.assertIsNone(ctrl.metric_value("rpm"))
            self.assertIsNone(ctrl.metric_value("vehicle_speed_kmh"))
            self.assertIsNone(ctrl.metric_value("gps_lat"))
            self.assertIn("Last observation", ctrl.describe_metric("selected_map"))
            self.assertIsNone(ctrl.watch_metric("watch_status"))
            self.assertFalse(ctrl.clear_watch())
            self.assertFalse(ctrl.send_watch_slots(()))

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
            self.assertAlmostEqual(ctrl.model.field_age("obd:rpm", now=2.5), 0.5, places=3)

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

            # Virtual parameter evaluation over protocol/external values works in neutral mode.
            from dataclasses import replace as _dc_replace
            from tools.can_dashboard.workspace import neutral_default_workspace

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
            self.assertAlmostEqual(ctrl.metric_value("fx:double_afr"), 25.6, places=2)

            # Neutral protocol publishing canonical rpm/vehicle_speed_kmh works via metric_value fallback.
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

            # MLG recording without a schema returns False cleanly instead of raising TypeError.
            with tempfile.TemporaryDirectory() as td:
                self.assertFalse(ctrl.start_recording(Path(td) / "neutral.mlg", force=True))
                self.assertIn("telemetry schema", ctrl.record_status)
        finally:
            ctrl.close()

        # 5. VqTelemetryV3Session.read_ecu_info tolerates >16 busy background CAN frames
        #    before 0x7E8 arrives, and wraps transport recv errors in ProtocolError.
        from tools.can_dashboard.protocols.base import ProtocolError

        def _busy_bus_script(_cid: int, payload: bytes) -> list[FrameRecord]:
            noise = [FrameRecord(0x180, b"\x00" * 8, 0.0, 0.0) for _ in range(40)]
            if payload[:3] == b"\x02\x09\x04":
                return noise + [FrameRecord(0x7E8, bytes.fromhex("03 7F 09 11 00 00 00 00"), 0.0, 0.0)]
            if payload[:3] == b"\x02\x21\x10":
                return noise + [FrameRecord(0x7E8, bytes.fromhex("07 61 10 4A 4B 30 38 41"), 0.0, 0.0)]
            return []

        busy_sess = proto.create_session(_ScriptedCanConn(_busy_bus_script))
        self.assertEqual(busy_sess.read_ecu_info(timeout_s=0.5).cal_id, "JK08A")

        # Stage recv_frame must receive the full remaining stage timeout (not prematurely capped at 50 ms).
        seen_timeouts: list[float] = []

        class _TimeoutInspectConn(_ScriptedCanConn):
            def recv_frame(self, timeout_s: float = 0.0) -> FrameRecord | None:
                seen_timeouts.append(timeout_s)
                return super().recv_frame(timeout_s=timeout_s)

        inspect_sess = proto.create_session(_TimeoutInspectConn(_ecu_script))
        self.assertEqual(inspect_sess.read_ecu_info(timeout_s=0.8).cal_id, "JK08A")
        self.assertTrue(any(t > 0.10 for t in seen_timeouts))

        class _BrokenRecvConn(_ScriptedCanConn):
            def recv_frame(self, timeout_s: float = 0.0) -> FrameRecord | None:
                del timeout_s
                raise OSError("bus unplugged")

        broken_sess = proto.create_session(_BrokenRecvConn(lambda _cid, _p: []))
        with self.assertRaises(ProtocolError):
            broken_sess.read_ecu_info(timeout_s=0.1)
        with self.assertRaises(ProtocolError):
            broken_sess.poll_once(timeout_s=0.01)

    def test_phase4e_plugin_sdk_starter_template_and_settings_persistence(self):
        import zipfile
        from tools.can_dashboard import settings as dashboard_settings
        from tools.can_dashboard.plugins import (
            DBC_CAN_PLUGIN_ID,
            DbcCanPlugin,
            VqHrPlugin,
            create_plugin_host,
            install_plugin_package,
            uninstall_plugin_package,
            verify_plugin_contract,
        )

        # 1. Starter plugin template passes frozen Plugin API v1.0 contract verification.
        starter_dir = Path(__file__).resolve().parents[1] / "plugins" / "starter_template"
        report = verify_plugin_contract(starter_dir)
        self.assertTrue(report.passed, msg=str(report.issues))
        self.assertEqual(report.plugin_id, "example.starter")
        self.assertEqual(report.warnings, ())
        self.assertIn("event_rule", report.owned_capabilities)
        self.assertIn("preset", report.owned_capabilities)

        # Built-in reference plugins also pass Plugin API v1.0 contract verification.
        self.assertTrue(verify_plugin_contract(VqHrPlugin()).passed)
        self.assertTrue(verify_plugin_contract(DbcCanPlugin()).passed)

        # 2. Package starter template as .zip, install into managed plugins dir, load, verify, uninstall.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            zip_src = root / "starter.zip"
            with zipfile.ZipFile(zip_src, "w") as zf:
                zf.write(starter_dir / "plugin.toml", "plugin.toml")
                zf.write(starter_dir / "plugin.py", "plugin.py")

            plugins_dir = root / "user_plugins"
            installed_path, manifest = install_plugin_package(zip_src, plugins_dir)
            self.assertEqual(manifest.plugin_id, "example.starter")
            self.assertEqual(installed_path, (plugins_dir / "example.starter.zip").resolve())
            self.assertTrue(verify_plugin_contract(installed_path).passed)

            # Duplicate install without overwrite raises FileExistsError; overwrite=True succeeds.
            with self.assertRaises(FileExistsError):
                install_plugin_package(zip_src, plugins_dir, overwrite=False)
            installed_again, _ = install_plugin_package(zip_src, plugins_dir, overwrite=True)
            self.assertEqual(installed_again, installed_path)

            host = create_plugin_host(include_vq_defaults=False, plugin_dirs=(plugins_dir,))
            rec = host.status("example.starter")
            assert rec is not None
            self.assertEqual(rec.state, "loaded")
            self.assertEqual(rec.source_path, str(installed_path))

            # Uninstall refuses paths outside plugins_dir, succeeds for managed zip.
            with self.assertRaises(ValueError):
                uninstall_plugin_package(zip_src, plugins_dir)
            self.assertTrue(uninstall_plugin_package(installed_path, plugins_dir))
            self.assertFalse(installed_path.exists())
            self.assertTrue(host.forget_plugin("example.starter"))
            self.assertIsNone(host.status("example.starter"))

            # Incompatible API version (2.0) fails contract verification and install_plugin_package.
            bad_dir = root / "future_plugin"
            bad_dir.mkdir()
            (bad_dir / "plugin.toml").write_text(
                '[plugin]\nid = "acme.future"\nname = "Future"\nversion = "1.0.0"\n'
                'api_version = "2.0"\nentrypoint = "p:create_plugin"\n',
                encoding="utf-8",
            )
            bad_report = verify_plugin_contract(bad_dir)
            self.assertFalse(bad_report.passed)
            self.assertTrue(any(i.code == "api_incompatible" for i in bad_report.errors))
            with self.assertRaises(ValueError):
                install_plugin_package(bad_dir, plugins_dir)

            # Live unload + re-enable of a built-in plugin (dbc_can).
            self.assertIsNotNone(host.get_plugin(DBC_CAN_PLUGIN_ID))
            self.assertTrue(host.unload_plugin(DBC_CAN_PLUGIN_ID))
            self.assertIsNone(host.get_plugin(DBC_CAN_PLUGIN_ID))
            host.load_core(include_entry_points=False, disabled_ids=())
            self.assertIsNotNone(host.get_plugin(DBC_CAN_PLUGIN_ID))

            # 3. Settings persist disabled_plugins (never core.workbench) and plugin_dirs.
            settings_path = root / "settings.json"
            saved = dashboard_settings.Settings(
                disabled_plugins=("dbc_can", "core.workbench", "example.starter"),
                plugin_dirs=(str(plugins_dir),),
            )
            dashboard_settings.save(settings_path, saved)
            reloaded = dashboard_settings.load(settings_path)
            self.assertEqual(reloaded.disabled_plugins, ("dbc_can", "example.starter"))
            self.assertEqual(reloaded.plugin_dirs, (str(plugins_dir),))

    def test_phase4e_dbc_can_protocol_intel_motorola_signed_mux_and_controller_recording(self):
        from tools.can_dashboard.controller import DashboardController
        from tools.can_dashboard.plugins import (
            DBC_CAN_PROTOCOL_ID,
            DbcCanProtocol,
            create_plugin_host,
        )
        from tools.can_dashboard.transport.base import TransportConfig, TransportConnection
        from tools.logs.telemetry_model import FrameRecord

        dbc_text = """
VERSION ""
NS_ :
BS_:
BU_: ECU ABS

BO_ 384 ENGINE_DATA: 8 ECU
 SG_ EngineSpeed : 0|16@1+ (0.25,0) [0|16383.75] "rpm" Vector__XXX
 SG_ IgnTiming : 16|8@1- (0.5,-10) [-74|53.5] "deg" Vector__XXX
 SG_ WheelTorque : 31|16@0- (0.1,0) [-3276.8|3276.7] "Nm" Vector__XXX
 SG_ BoostRaw12 : 43|12@0+ (1,0) [0|4095] "counts" Vector__XXX

BO_ 2147484160 EXT_MUX_MSG: 8 ECU
 SG_ MuxSel M : 0|8@1+ (1,0) [0|255] "" Vector__XXX
 SG_ Bank1Afr m0 : 8|16@1+ (0.01,0) [0|655.35] "AFR" Vector__XXX
 SG_ Bank2Afr m1 : 8|16@1+ (0.01,0) [0|655.35] "AFR" Vector__XXX

CM_ SG_ 384 EngineSpeed "Crankshaft rotational speed";
VAL_ 384 IgnTiming 0 "TDC" ;
"""
        proto = DbcCanProtocol()
        db = proto.add_dbc_text(dbc_text, source_name="test.dbc")
        self.assertEqual(len(db.messages()), 2)
        params = proto.supported_parameters()
        keys = {p.key for p in params}
        self.assertIn("dbc:engine_data.enginespeed", keys)
        self.assertIn("dbc:engine_data.igntiming", keys)
        self.assertIn("dbc:engine_data.wheeltorque", keys)
        self.assertIn("dbc:engine_data.boostraw12", keys)
        self.assertIn("dbc:ext_mux_msg.bank1afr", keys)
        self.assertIn("dbc:ext_mux_msg.bank2afr", keys)

        # Build exact payload for 0x180 (384):
        # - EngineSpeed: 3200.0 rpm -> raw 12800 = 0x3200 -> Intel bytes[0:2] = 00 32
        # - IgnTiming: -15.0 deg -> (-15 - (-10))/0.5 = -10 -> signed 8-bit 0xF6 -> byte[2] = F6
        # - WheelTorque: -25.0 Nm -> raw -250 = 0xFF06 -> Motorola start_bit=31 len=16 -> bytes[3:5] = FF 06
        # - BoostRaw12: 0xABC = 2748 -> Motorola start_bit=43 (byte 5 bit 3) len=12 -> byte[5]=0A, byte[6]=BC
        frame_180 = FrameRecord(
            0x180,
            bytes([0x00, 0x32, 0xF6, 0xFF, 0x06, 0x0A, 0xBC, 0x00]),
            1.0,
            1.0,
        )
        # Extended 29-bit ID 0x200 (2147484160 = 0x80000200):
        # Mux=0 -> Bank1Afr = 1470 * 0.01 = 14.70 (0x05BE -> Intel BE 05)
        frame_ext_m0 = FrameRecord(
            0x200,
            bytes([0x00, 0xBE, 0x05, 0x00, 0x00, 0x00, 0x00, 0x00]),
            1.1,
            1.1,
            is_extended_id=True,
        )
        # Mux=1 -> Bank2Afr = 1280 * 0.01 = 12.80 (0x0500 -> Intel 00 05)
        frame_ext_m1 = FrameRecord(
            0x200,
            bytes([0x01, 0x00, 0x05, 0x00, 0x00, 0x00, 0x00, 0x00]),
            1.2,
            1.2,
            is_extended_id=True,
        )

        class _MemCanConn(TransportConnection):
            def __init__(self, frames):
                super().__init__(TransportConfig("mock", "mock", "mock0"))
                self._frames = list(frames)

            def open(self) -> None:
                self._open = True

            def close(self) -> None:
                self._open = False

            def recv_frame(self, timeout_s: float = 0.0):
                del timeout_s
                return self._frames.pop(0) if self._frames else None

        # Live poll_once decoding:
        sess = proto.create_session(_MemCanConn([frame_180, frame_ext_m0, frame_ext_m1]))
        sample = sess.poll_once(timeout_s=0.01)
        self.assertEqual(sample.protocol_id, DBC_CAN_PROTOCOL_ID)
        self.assertAlmostEqual(sample.values["dbc:engine_data.enginespeed"], 3200.0, places=3)
        self.assertAlmostEqual(sample.values["dbc:engine_data.igntiming"], -15.0, places=3)
        self.assertAlmostEqual(sample.values["dbc:engine_data.wheeltorque"], -25.0, places=3)
        self.assertAlmostEqual(sample.values["dbc:engine_data.boostraw12"], 2748.0, places=3)
        self.assertAlmostEqual(sample.values["dbc:ext_mux_msg.bank1afr"], 14.70, places=3)
        self.assertAlmostEqual(sample.values["dbc:ext_mux_msg.bank2afr"], 12.80, places=3)

        # Trace replay decoding:
        trace_samples = sess.decode_trace_frames([frame_180, frame_ext_m0])
        self.assertEqual(len(trace_samples), 2)
        self.assertIn("dbc:ext_mux_msg.bank1afr", trace_samples[1].values)
        self.assertNotIn("dbc:ext_mux_msg.bank2afr", trace_samples[1].values)

        # Feed decoded DBC sample into neutral DashboardController -> ChannelCatalog + CSV recording.
        host = create_plugin_host(include_vq_defaults=False)
        ctrl = DashboardController(plugin_host=host)
        try:
            self.assertTrue(
                ctrl.ingest_protocol_sample(
                    sample,
                    channels=params,
                    session_id="dbc-live",
                    now=2.0,
                )
            )
            self.assertIn("dbc:engine_data.enginespeed", ctrl.catalog)
            self.assertAlmostEqual(ctrl.metric_value("dbc:engine_data.enginespeed"), 3200.0, places=2)
            self.assertAlmostEqual(ctrl.metric_value("dbc:engine_data.wheeltorque"), -25.0, places=2)
            with tempfile.TemporaryDirectory() as td:
                csv_path = Path(td) / "dbc_capture.csv"
                self.assertTrue(ctrl.start_csv_recording(csv_path, force=True))
                ctrl.record_snapshot(None, ctrl.clock.monotonic() + 0.05)
                ctrl.stop_recording()
                csv_text = csv_path.read_text(encoding="utf-8")
                self.assertIn("EngineSpeed", csv_text)
                self.assertIn("3200", csv_text)
        finally:
            ctrl.close()

    def test_phase4e_round1_review_fixes_sdk_host_dbc_and_controller(self):
        import os
        import sys
        import zipfile
        import zipimport
        from tools.can_dashboard import settings as dashboard_settings
        from tools.can_dashboard.controller import DashboardController
        from tools.can_dashboard.extensions import MenuContribution
        from tools.can_dashboard.plugins import (
            DbcCanPlugin,
            DbcCanProtocol,
            PluginHost,
            PluginManifest,
            create_plugin_host,
            inspect_plugin_package,
            install_plugin_package,
            load_dbc_file,
            uninstall_plugin_package,
            verify_plugin_contract,
        )
        from tools.can_dashboard.transport.base import TransportConfig, TransportConnection
        from tools.logs.telemetry_model import FrameRecord

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plugins_dir = root / "plugins"
            plugins_dir.mkdir()

            def _make_dir_plugin(base: Path, version: str, helper_val: str) -> Path:
                base.mkdir(parents=True, exist_ok=True)
                (base / "plugin.toml").write_text(
                    f'[plugin]\nid = "acme.upgrade"\nname = "Upgrade"\nversion = "{version}"\n'
                    'api_version = "1.0"\nentrypoint = "pkg.entry:create_plugin"\n',
                    encoding="utf-8",
                )
                pkg = base / "pkg"
                pkg.mkdir(exist_ok=True)
                (pkg / "__init__.py").write_text("", encoding="utf-8")
                (pkg / "helper.py").write_text(f"VAL = {helper_val!r}\n", encoding="utf-8")
                (pkg / "entry.py").write_text(
                    "from .helper import VAL\n"
                    "from tools.can_dashboard.plugins import PluginManifest\n"
                    "class _P:\n"
                    f"    manifest = PluginManifest(plugin_id='acme.upgrade', name='Upgrade', version={version!r})\n"
                    "    value = VAL\n"
                    "    def register_core(self, ctx):\n"
                    "        pass\n"
                    "def create_plugin():\n"
                    "    return _P()\n",
                    encoding="utf-8",
                )
                return base

            def _make_zip_plugin(dest_zip: Path, version: str, helper_val: str) -> Path:
                with zipfile.ZipFile(dest_zip, "w") as zf:
                    zf.writestr(
                        "plugin.toml",
                        f'[plugin]\nid = "acme.upgrade"\nname = "Upgrade"\nversion = "{version}"\n'
                        'api_version = "1.0"\nentrypoint = "pkg.entry:create_plugin"\n',
                    )
                    zf.writestr("pkg/__init__.py", "")
                    zf.writestr("pkg/helper.py", f"VAL = {helper_val!r}\n")
                    zf.writestr(
                        "pkg/entry.py",
                        "from .helper import VAL\n"
                        "from tools.can_dashboard.plugins import PluginManifest\n"
                        "class _P:\n"
                        f"    manifest = PluginManifest(plugin_id='acme.upgrade', name='Upgrade', version={version!r})\n"
                        "    value = VAL\n"
                        "    def register_core(self, ctx):\n"
                        "        pass\n"
                        "def create_plugin():\n"
                        "    return _P()\n",
                    )
                return dest_zip

            # 1. Format collision (.zip vs dir) + live reload clearing sys.modules & zipimport cache.
            dir_v1 = _make_dir_plugin(root / "src_v1", "1.0.0", "from-dir-v1")
            dir_v2 = _make_dir_plugin(root / "src_v2", "2.0.0", "from-dir-v2")
            zip_v1 = _make_zip_plugin(root / "src_v1.zip", "1.1.0", "from-zip-v1")
            zip_v2 = _make_zip_plugin(root / "src_v2.zip", "2.1.0", "from-zip-v2")

            installed_dir, _ = install_plugin_package(dir_v1, plugins_dir)
            with self.assertRaises(FileExistsError):
                install_plugin_package(zip_v1, plugins_dir, overwrite=False)

            host = create_plugin_host(include_vq_defaults=False, plugin_dirs=(plugins_dir,))
            self.assertEqual(host.get_plugin("acme.upgrade").value, "from-dir-v1")

            # Upgrade directory plugin in place: submodule helper.py must reflect v2.
            install_plugin_package(dir_v2, plugins_dir, overwrite=True)
            host.unload_plugin("acme.upgrade")
            host.load_core(include_entry_points=False, plugin_dirs=(plugins_dir,))
            self.assertEqual(host.get_plugin("acme.upgrade").value, "from-dir-v2")

            # Replace directory with zip (overwrite=True removes old dir) and then upgrade zip v1 -> v2.
            installed_zip, _ = install_plugin_package(zip_v1, plugins_dir, overwrite=True)
            self.assertFalse(installed_dir.exists())
            self.assertTrue(installed_zip.is_file())
            host.unload_plugin("acme.upgrade")
            host.load_core(include_entry_points=False, plugin_dirs=(plugins_dir,))
            self.assertEqual(host.get_plugin("acme.upgrade").value, "from-zip-v1")

            install_plugin_package(zip_v2, plugins_dir, overwrite=True)
            host.unload_plugin("acme.upgrade")
            host.load_core(include_entry_points=False, plugin_dirs=(plugins_dir,))
            self.assertEqual(host.status("acme.upgrade").state, "loaded")
            self.assertEqual(host.get_plugin("acme.upgrade").value, "from-zip-v2")

            # 2. Symlink and nested-path safety in inspect/install/uninstall.
            outside_file = root / "secret.txt"
            outside_file.write_text("secret", encoding="utf-8")
            sym_dir = root / "sym_plugin"
            _make_dir_plugin(sym_dir, "1.0.0", "x")
            os.symlink(outside_file, sym_dir / "leak.txt")
            with self.assertRaises(ValueError):
                inspect_plugin_package(sym_dir)
            with self.assertRaises(ValueError):
                install_plugin_package(sym_dir, plugins_dir)

            # Nested path inside installed directory must be refused by uninstall_plugin_package.
            real_sub = plugins_dir / "real_dir"
            real_sub.mkdir()
            nested_file = real_sub / "plugin.py"
            nested_file.write_text("# x\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                uninstall_plugin_package(nested_file, plugins_dir)
            # Symlink inside plugins_dir removes only the symlink, preserving target.
            alias_link = plugins_dir / "alias_link"
            os.symlink(real_sub, alias_link)
            self.assertTrue(uninstall_plugin_package(alias_link, plugins_dir))
            self.assertFalse(alias_link.is_symlink())
            self.assertTrue(real_sub.is_dir())
            # Broken symlink inside plugins_dir is also removed cleanly.
            broken_link = plugins_dir / "broken_link"
            os.symlink(root / "does_not_exist", broken_link)
            self.assertTrue(uninstall_plugin_package(broken_link, plugins_dir))
            self.assertFalse(broken_link.is_symlink())

            # 3. Case-insensitive status()/forget_plugin() and live built-in spoofing protection.
            bad_upper = plugins_dir / "BadUpper"
            bad_upper.mkdir()
            (bad_upper / "plugin.toml").write_text("not valid toml [[[", encoding="utf-8")
            spoof_core = plugins_dir / "spoof_core"
            spoof_core.mkdir()
            (spoof_core / "plugin.toml").write_text(
                '[plugin]\nid = "core.workbench"\nname = "Spoof"\nversion = "9.0.0"\n'
                'api_version = "99.0"\nentrypoint = "p:create_plugin"\n',
                encoding="utf-8",
            )
            host2 = create_plugin_host(include_vq_defaults=False, plugin_dirs=(plugins_dir,))
            self.assertEqual(host2.status("core.workbench").state, "loaded")
            self.assertIn("core.workbench", host2.loaded_plugin_ids())
            self.assertIsNotNone(host2.status("dir:BadUpper"))
            self.assertTrue(host2.forget_plugin("dir:BadUpper"))
            self.assertIsNone(host2.status("dir:BadUpper"))
            # Re-running load_core(disabled_ids=...) must not corrupt already-loaded plugin status.
            host2.load_core(
                include_entry_points=False,
                plugin_dirs=(plugins_dir,),
                disabled_ids=("acme.upgrade",),
            )
            self.assertEqual(host2.status("acme.upgrade").state, "loaded")

            # 4. verify_plugin_contract: leading underscore dir, flash capability, empty menu,
            #    non-callable register_ui, and zero sys.modules / zipimport cache leaks.
            under_dir = _make_dir_plugin(root / "_underscore_pkg", "1.0.0", "u")
            before_mods = set(sys.modules.keys())
            under_report = verify_plugin_contract(under_dir)
            self.assertTrue(under_report.passed, msg=str(under_report.issues))
            after_mods = {k for k in sys.modules if k not in before_mods and k.startswith("_vq_plugin_")}
            self.assertEqual(after_mods, set())
            zcache = getattr(zipimport, "_zip_directory_cache", {})
            self.assertFalse(any("vq_plugin_verify_" in k for k in zcache))

            class _FlashAndEmptyMenuPlugin:
                manifest = PluginManifest(
                    plugin_id="test.flash_menu",
                    name="Flash & Menu",
                    version="1.0.0",
                    capabilities=("flasher",),
                )

                class _FakeFlash:
                    provider_id = "test.flash"
                    display_name = "Test Flash"

                def register_core(self, ctx):
                    ctx.register_flash(self._FakeFlash())
                    ctx.register_menu(MenuContribution(menu_id="empty.menu", title="Empty", items=()))

            fm_report = verify_plugin_contract(_FlashAndEmptyMenuPlugin())
            self.assertTrue(fm_report.passed, msg=str(fm_report.issues))
            self.assertEqual(fm_report.warnings, ())

            class _BadRegisterUiPlugin:
                manifest = PluginManifest(plugin_id="test.bad_ui", name="Bad UI", version="1.0.0")
                register_ui = "not-callable"

                def register_core(self, ctx):
                    del ctx

            bad_ui_report = verify_plugin_contract(_BadRegisterUiPlugin())
            self.assertFalse(bad_ui_report.passed)
            self.assertTrue(any(i.code == "invalid_register_ui" for i in bad_ui_report.errors))

            # 5. DBC parser & protocol fixes: VAL_ with ';', extended mux m0M before M,
            #    duplicate message names across CAN IDs, UTF-8 BOM + CP1252, selected logparam filter.
            dbc_edge = (
                '\ufeffBO_ 100 Sensor: 8 ECU\n'
                ' SG_ Temp : 0|8@1+ (1,0) [0|255] "degC" Vector__XXX\n'
                ' SG_ battery_v : 8|8@1+ (0.1,0) [0|25.5] "V" Vector__XXX\n'
                'BO_ 200 Sensor: 8 ECU\n'
                ' SG_ Temp : 0|8@1+ (1,0) [0|255] "degC" Vector__XXX\n'
                'BO_ 300 EXT_MUX: 8 ECU\n'
                ' SG_ SubMux m0M : 8|8@1+ (1,0) [0|255] "" Vector__XXX\n'
                ' SG_ RootMux M : 0|8@1+ (1,0) [0|255] "" Vector__XXX\n'
                ' SG_ ValA m0 : 16|8@1+ (1,0) [0|255] "" Vector__XXX\n'
                'VAL_ 100 Temp 0 "Idle; off" 1 "Active; on" ;\n'
            )
            dbc_file = root / "edge.dbc"
            dbc_file.write_bytes(dbc_edge.encode("utf-8"))
            parsed_edge = load_dbc_file(dbc_file)
            m100 = parsed_edge.get_message(100)
            assert m100 is not None
            self.assertEqual(m100.signals[0].choices, {0: "Idle; off", 1: "Active; on"})
            # Extended mux: RootMux=0, SubMux=5, ValA=42 -> ValA must decode.
            m300 = parsed_edge.get_message(300)
            assert m300 is not None
            self.assertEqual(m300.decode(bytes([0, 5, 42, 0, 0, 0, 0, 0]))["ValA"], 42.0)

            proto = DbcCanProtocol(dbc_paths=(dbc_file,))
            param_keys = {p.key for p in proto.supported_parameters()}
            self.assertIn("dbc:sensor_0x64.temp", param_keys)
            self.assertIn("dbc:sensor_0xc8.temp", param_keys)
            # Qualified logparam must not collide with bare ECU key "battery_v".
            lp_set = {p.logparam for p in proto.supported_parameters()}
            self.assertNotIn("battery_v", lp_set)

            class _MemConn(TransportConnection):
                def __init__(self, frames):
                    super().__init__(TransportConfig("mock", "mock", "mock0"))
                    self._frames = list(frames)

                def open(self) -> None:
                    self._open = True

                def close(self) -> None:
                    self._open = False

                def recv_frame(self, timeout_s: float = 0.0):
                    del timeout_s
                    return self._frames.pop(0) if self._frames else None

            sess = proto.create_session(
                _MemConn(
                    [
                        FrameRecord(100, bytes([25, 140, 0, 0, 0, 0, 0, 0]), 1.0, 1.0),
                        FrameRecord(200, bytes([99, 0, 0, 0, 0, 0, 0, 0]), 1.1, 1.1),
                    ]
                )
            )
            sess.select_parameters(("dbc:sensor_0x64.temp",))
            filtered = sess.poll_once(timeout_s=0.01)
            self.assertEqual(set(filtered.values.keys()), {"dbc:sensor_0x64.temp"})
            self.assertEqual(set(filtered.logparam_values.keys()), {"dbc:sensor_0x64.temp"})
            # Dynamic clear_dbc() propagates to existing session.
            proto.clear_dbc()
            self.assertEqual(sess.available_parameters(), ())

            # 6. Controller neutral settings persistence + passive CAN protocol tap lifecycle.
            s_path = root / "neutral_settings.json"
            dashboard_settings.save(
                s_path,
                dashboard_settings.Settings(disabled_plugins=("vq_hr",), theme="day"),
            )
            neutral_host = create_plugin_host(include_vq_defaults=True, disabled_ids=("vq_hr",))
            ctrl = DashboardController(settings_path=s_path, plugin_host=neutral_host)
            try:
                self.assertEqual(ctrl.settings.disabled_plugins, ("vq_hr",))
                self.assertEqual(ctrl.settings.theme, "day")
                dbc_plugin = neutral_host.get_plugin("dbc_can")
                assert isinstance(dbc_plugin, DbcCanPlugin)
                dbc_plugin.protocol.load_dbc(dbc_file)
                ctrl.register_can_protocol_tap(
                    "dbc_can",
                    lambda f, now: dbc_plugin.protocol.decode_frame(
                        int(f.arbitration_id),
                        bytes(f.data),
                        is_extended_id=bool(f.is_extended_id),
                        timestamp=now,
                    ),
                    dbc_plugin.protocol.supported_parameters(),
                )
                self.assertIn("dbc:sensor_0x64.temp", ctrl.catalog)
                # Survives protocol channel rebuild and base_catalog(include_replay=False).
                ctrl._rebuild_protocol_channel_defs()
                self.assertIn("dbc:sensor_0x64.temp", ctrl.base_catalog(include_replay=False))
                # Live FrameRecord decoded through pump_step tap.
                from tools.can_dashboard.inbox import Origin

                port = ctrl.inbox.producer(Origin("source", 1, ctrl.generation))
                port.post(FrameRecord(100, bytes([42, 138, 0, 0, 0, 0, 0, 0]), 5.0, 5.0))
                ctrl.pump_step(now=5.0)
                self.assertAlmostEqual(ctrl.metric_value("dbc:sensor_0x64.temp"), 42.0, places=2)
                # Unregister removes catalog entries and live values cleanly.
                self.assertTrue(ctrl.unregister_can_protocol_tap("dbc_can"))
                self.assertNotIn("dbc:sensor_0x64.temp", ctrl.catalog)
                self.assertIsNone(ctrl.metric_value("dbc:sensor_0x64.temp"))
            finally:
                ctrl.close()

    def test_phase4e_round2_review_fixes_neutral_hero_live_csv_host_and_dbc(self):
        import os
        import sys
        import zipfile
        from tools.can_dashboard import settings as dashboard_settings
        from tools.can_dashboard.controller import DashboardController
        from tools.can_dashboard.extensions import WidgetTypeSpec
        from tools.can_dashboard.inbox import Origin
        from tools.can_dashboard.plugins import (
            DbcCanProtocol,
            PluginHost,
            PluginManifest,
            create_plugin_host,
            inspect_plugin_package,
        )
        from tools.can_dashboard.workspace import TabSpec, WidgetSpec, Workspace
        from tools.logs.telemetry_model import FrameRecord

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1. Neutral mode preserves persisted hero + plugin widgets across settings load/save.
            class _WidgetPlugin:
                manifest = PluginManifest(
                    plugin_id="acme.custom_widget",
                    name="Custom Widget",
                    version="1.0.0",
                    capabilities=("widget",),
                )

                def register_core(self, ctx):
                    ctx.register_widget(
                        WidgetTypeSpec(
                            type_id="acme.gauge",
                            label="Acme Gauge",
                            default_w=4,
                            default_h=3,
                        )
                    )

            s_path = root / "settings.json"
            custom_ws = Workspace(
                tabs=(
                    TabSpec(
                        id="t1",
                        name="Custom",
                        widgets=(
                            WidgetSpec(
                                id="w1",
                                type="acme.gauge",
                                title="Acme",
                                ids=(),
                                x=0,
                                y=0,
                                w=4,
                                h=3,
                            ),
                        ),
                    ),
                ),
                active_tab_id="t1",
            )
            dashboard_settings.save(
                s_path,
                dashboard_settings.Settings(
                    hero=("rpm", "coolant_temp_c"),
                    workspace=custom_ws,
                    disabled_plugins=("vq_hr",),
                ),
            )
            neutral_host = create_plugin_host(include_vq_defaults=True, disabled_ids=("vq_hr",))
            neutral_host.register_builtin(_WidgetPlugin())
            neutral_host.load_core(include_entry_points=False, disabled_ids=("vq_hr",))
            ctrl = DashboardController(settings_path=s_path, plugin_host=neutral_host)
            try:
                self.assertEqual(ctrl.settings.hero, ("rpm", "coolant_temp_c"))
                self.assertIsNotNone(ctrl.settings.workspace)
                self.assertEqual(ctrl.settings.workspace.tabs[0].widgets[0].type, "acme.gauge")
                ctrl.store_settings(theme="day")
                ctrl.flush_settings(timeout=2.0)
                raw_doc = dashboard_settings.load(
                    s_path,
                    catalog=None,
                    registry=neutral_host.widgets,
                    dock_registry=neutral_host.docks,
                )
                self.assertEqual(raw_doc.hero, ("rpm", "coolant_temp_c"))
                self.assertEqual(raw_doc.disabled_plugins, ("vq_hr",))

                # 2. Live CSV recording captures passive DBC tap rows when source_state == "connected"
                #    and re-registering tap clears dropped/renamed keys from model.
                proto = DbcCanProtocol()
                proto.add_dbc_text(
                    'BO_ 100 Sensor: 8 ECU\n'
                    ' SG_ Temp : 0|8@1+ (1,0) [0|255] "degC" Vector__XXX\n'
                )
                ctrl.register_can_protocol_tap(
                    "dbc_can",
                    lambda f, now: proto.decode_frame(
                        int(f.arbitration_id),
                        bytes(f.data),
                        is_extended_id=bool(f.is_extended_id),
                        timestamp=now,
                    ),
                    proto.supported_parameters(),
                )
                ctrl.set_source_status("connected", "live mock")
                csv_out = root / "live_dbc.csv"
                self.assertTrue(ctrl.start_csv_recording(csv_out, force=True))
                t0 = ctrl.clock.monotonic() + 0.05
                port = ctrl.inbox.producer(Origin("source", 1, ctrl.generation))
                port.post(FrameRecord(100, bytes([37, 0, 0, 0, 0, 0, 0, 0]), t0, t0))
                ctrl.pump_step(now=t0)
                ctrl.stop_recording()
                self.assertTrue(csv_out.is_file())
                csv_text = csv_out.read_text(encoding="utf-8")
                self.assertIn("37", csv_text)
                self.assertAlmostEqual(ctrl.metric_value("dbc:sensor.temp"), 37.0, places=2)

                # Adding colliding message renames 0x64 to dbc:sensor_0x64.temp; old key must be cleared.
                proto.add_dbc_text(
                    'BO_ 200 Sensor: 8 ECU\n'
                    ' SG_ Press : 0|8@1+ (1,0) [0|255] "kPa" Vector__XXX\n'
                )
                ctrl.register_can_protocol_tap(
                    "dbc_can",
                    lambda f, now: proto.decode_frame(
                        int(f.arbitration_id),
                        bytes(f.data),
                        is_extended_id=bool(f.is_extended_id),
                        timestamp=now,
                    ),
                    proto.supported_parameters(),
                )
                self.assertNotIn("dbc:sensor.temp", ctrl.catalog)
                self.assertIsNone(ctrl.metric_value("dbc:sensor.temp"))
            finally:
                ctrl.close()

            # 3. DBC collision disambiguation: signals (Foo/foo/foo_2), messages (Eng/ENG/Eng_0x100),
            #    and logparam separator (Eng.Temp_Oil vs Eng_Temp.Oil).
            col_proto = DbcCanProtocol()
            col_proto.add_dbc_text(
                'BO_ 256 Eng: 8 ECU\n'
                ' SG_ Foo : 0|8@1+ (1,0) [0|255] "" Vector__XXX\n'
                ' SG_ foo : 8|8@1+ (1,0) [0|255] "" Vector__XXX\n'
                ' SG_ foo_2 : 16|8@1+ (1,0) [0|255] "" Vector__XXX\n'
                ' SG_ Temp_Oil : 24|8@1+ (1,0) [0|255] "" Vector__XXX\n'
                'BO_ 512 ENG: 8 ECU\n'
                ' SG_ Bar : 0|8@1+ (1,0) [0|255] "" Vector__XXX\n'
                'BO_ 768 Eng_0x100: 8 ECU\n'
                ' SG_ Baz : 0|8@1+ (1,0) [0|255] "" Vector__XXX\n'
                'BO_ 1024 Eng_Temp: 8 ECU\n'
                ' SG_ Oil : 0|8@1+ (1,0) [0|255] "" Vector__XXX\n'
            )
            col_params = col_proto.supported_parameters()
            self.assertEqual(len(col_params), 7)
            self.assertEqual(len({p.key for p in col_params}), 7)
            self.assertEqual(len({p.logparam for p in col_params}), 7)

            # 4. PluginHost: standalone .py idempotent load (no re-exec), no duplicate record explosion,
            #    symlink rejection in plugins_dir, disabled built-in protection, duplicate zip entry check.
            pdir = root / "ext_plugins"
            pdir.mkdir()
            counter_file = root / "py_loads.txt"
            py_plug = pdir / "standalone.py"
            py_plug.write_text(
                f"from pathlib import Path\n"
                f"from tools.can_dashboard.plugins import PluginManifest\n"
                f"p = Path({str(counter_file)!r})\n"
                f"p.write_text((p.read_text() if p.exists() else '') + 'x', encoding='utf-8')\n"
                f"class _P:\n"
                f"    manifest = PluginManifest(plugin_id='ext.standalone', name='Standalone', version='1.0.0')\n"
                f"    def register_core(self, ctx):\n"
                f"        del ctx\n"
                f"def create_plugin():\n"
                f"    return _P()\n",
                encoding="utf-8",
            )
            # Duplicate spoofing core.workbench AND spoofing disabled built-in vq_hr.
            for folder_name, target_id in (("spoof_core", "core.workbench"), ("spoof_vq", "vq_hr")):
                sd = pdir / folder_name
                sd.mkdir()
                (sd / "plugin.toml").write_text(
                    f'[plugin]\nid = "{target_id}"\nname = "Spoof"\nversion = "1.0.0"\n'
                    'api_version = "99.0"\nentrypoint = "m:create_plugin"\n',
                    encoding="utf-8",
                )
            # Symlink inside plugin directory must be rejected by PluginHost before import.
            outside_py = root / "outside_evil.py"
            outside_py.write_text("raise RuntimeError('should never execute')\n", encoding="utf-8")
            sym_plug = pdir / "sym_dir_plug"
            sym_plug.mkdir()
            (sym_plug / "plugin.toml").write_text(
                '[plugin]\nid = "ext.sym_evil"\nname = "Sym"\nversion = "1.0.0"\n'
                'api_version = "1.0"\nentrypoint = "evil:create_plugin"\n',
                encoding="utf-8",
            )
            os.symlink(outside_py, sym_plug / "evil.py")

            h = create_plugin_host(
                include_vq_defaults=True,
                plugin_dirs=(pdir,),
                disabled_ids=("vq_hr",),
            )
            # Run load_core three more times: standalone.py must execute only once,
            # and duplicate records must not multiply.
            for _ in range(3):
                h.load_core(include_entry_points=False, plugin_dirs=(pdir,), disabled_ids=("vq_hr",))
            self.assertEqual(counter_file.read_text(encoding="utf-8"), "x")
            vq_rec = h.status("vq_hr")
            assert vq_rec is not None
            self.assertEqual(vq_rec.state, "disabled")
            self.assertTrue(vq_rec.manifest is not None and vq_rec.manifest.builtin)
            dup_core = [r for r in h.statuses() if r.plugin_id.startswith("core.workbench@")]
            self.assertEqual(len(dup_core), 1)
            sym_rec = h.status("dir:sym_dir_plug")
            assert sym_rec is not None
            self.assertEqual(sym_rec.state, "failed")
            self.assertIn("symlink", sym_rec.error.lower())

            # Duplicate zip entry rejected by inspect_plugin_package.
            dup_zip = root / "dup_entry.zip"
            with zipfile.ZipFile(dup_zip, "w") as zf:
                zf.writestr("plugin.toml", '[plugin]\nid="a.b"\nname="A"\nversion="1"\nentrypoint="p:c"\n')
                zf.writestr("plugin.toml", '[plugin]\nid="a.b"\nname="B"\nversion="1"\nentrypoint="p:c"\n')
            with self.assertRaises(ValueError):
                inspect_plugin_package(dup_zip)

    def test_round3_review_invariants_rollback_duplicates_recording_replay_and_sdk(self) -> None:
        import os
        import stat
        import sys
        import zipfile
        from unittest import mock

        from tools.can_dashboard.controller import DashboardController
        from tools.can_dashboard.inbox import Origin
        from tools.can_dashboard.model import FrameRecord
        from tools.can_dashboard.plugins import create_plugin_host
        from tools.can_dashboard.plugins.dbc_can import DbcCanPlugin
        from tools.can_dashboard.plugins.host import (
            _load_entrypoint_from_dir,
            _load_entrypoint_from_zip,
            _parse_entrypoint,
            _unique_mod_name,
        )
        from tools.can_dashboard.plugins.sdk import (
            inspect_plugin_package,
            install_plugin_package,
        )
        from tools.can_dashboard.protocols import ProtocolParameter, ProtocolSample
        from tools.can_dashboard.recording import TelemetryMlgRecorder

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1) _load_entrypoint_from_dir & _load_entrypoint_from_zip clean up submodules on
            #    import error AND on missing entrypoint AttributeError.
            bad_dir = root / "bad_sub_dir"
            (bad_dir / "pkg").mkdir(parents=True)
            (bad_dir / "pkg" / "__init__.py").write_text("from . import helper\n", encoding="utf-8")
            (bad_dir / "pkg" / "helper.py").write_text("VAL = 1\n", encoding="utf-8")
            (bad_dir / "pkg" / "entry.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
            dir_root_mod = _unique_mod_name("pkg", f"{bad_dir.resolve()}::pkg")
            with self.assertRaises(RuntimeError):
                _load_entrypoint_from_dir(bad_dir, "pkg.entry:create_plugin")
            self.assertEqual(
                [k for k in sys.modules if k == dir_root_mod or k.startswith(f"{dir_root_mod}.")],
                [],
            )

            # Missing attribute must also roll back loaded modules.
            (bad_dir / "pkg" / "entry.py").write_text("OK = 1\n", encoding="utf-8")
            with self.assertRaises(AttributeError):
                _load_entrypoint_from_dir(bad_dir, "pkg.entry:missing_attr")
            self.assertEqual(
                [k for k in sys.modules if k == dir_root_mod or k.startswith(f"{dir_root_mod}.")],
                [],
            )

            bad_zip = root / "bad_sub.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("pkg/__init__.py", "from . import helper\n")
                zf.writestr("pkg/helper.py", "VAL = 1\n")
                zf.writestr("pkg/entry.py", "OK = 1\n")
            zip_root_mod = _unique_mod_name("zip", str(bad_zip.resolve()))
            with self.assertRaises(AttributeError):
                _load_entrypoint_from_zip(bad_zip, "pkg.entry:missing_attr")
            self.assertEqual(
                [k for k in sys.modules if k == zip_root_mod or k.startswith(f"{zip_root_mod}.")],
                [],
            )

            # 2) _parse_entrypoint rejects non-identifier module segments and NUL bytes.
            for bad_ep in ("bad name:fn", "a\x00b:fn", "123mod:fn"):
                with self.assertRaises(ValueError):
                    _parse_entrypoint(bad_ep)

            # 3) ZIP validation rejects dot-segment duplicates ("./plugin.toml") and
            #    directory/file collisions ("plugin.toml/" + "plugin.toml") and Unix S_ISDIR.
            dot_dup_zip = root / "dot_dup.zip"
            with zipfile.ZipFile(dot_dup_zip, "w") as zf:
                zf.writestr("plugin.toml", '[plugin]\nid="a.b"\nname="A"\nversion="1"\nentrypoint="p:c"\n')
                zf.writestr("./plugin.toml", '[plugin]\nid="a.b"\nname="B"\nversion="1"\nentrypoint="p:c"\n')
            with self.assertRaises(ValueError):
                inspect_plugin_package(dot_dup_zip)

            dir_collide_zip = root / "dir_collide.zip"
            with zipfile.ZipFile(dir_collide_zip, "w") as zf:
                zf.writestr("plugin.toml/", "")
                zf.writestr("plugin.toml", '[plugin]\nid="a.b"\nname="A"\nversion="1"\nentrypoint="p:c"\n')
            with self.assertRaises(ValueError):
                inspect_plugin_package(dir_collide_zip)

            unix_dir_zip = root / "unix_dir.zip"
            with zipfile.ZipFile(unix_dir_zip, "w") as zf:
                zi = zipfile.ZipInfo("plugin.toml")
                zi.external_attr = (stat.S_IFDIR | 0o755) << 16
                zf.writestr(zi, b"")
            with self.assertRaises(ValueError):
                inspect_plugin_package(unix_dir_zip)

            # 4) Disabled external plugin is not overwritten by a second duplicate external
            #    plugin, AND fixing a corrupt .zip prunes its stale fallback zip:<stem> record.
            pdir = root / "plugins"
            pdir.mkdir()
            for folder_name, ver in (("a_first", "1.0.0"), ("b_second", "2.0.0")):
                d = pdir / folder_name
                d.mkdir()
                (d / "plugin.toml").write_text(
                    f'[plugin]\nid = "acme.dup"\nname = "Dup {ver}"\nversion = "{ver}"\n'
                    'api_version = "1.0"\nentrypoint = "mod:create_plugin"\n',
                    encoding="utf-8",
                )
                (d / "mod.py").write_text(
                    "from tools.can_dashboard.plugins.api import PluginManifest\n"
                    "class P:\n"
                    f"    manifest = PluginManifest(plugin_id='acme.dup', name='Dup', version='{ver}')\n"
                    "    def register_core(self, ctx): pass\n"
                    "def create_plugin(): return P()\n",
                    encoding="utf-8",
                )
            fix_zip = pdir / "acme.fix.zip"
            with zipfile.ZipFile(fix_zip, "w") as zf:
                zf.writestr("plugin.toml", "broken toml [[[")

            h = create_plugin_host(
                include_vq_defaults=False,
                plugin_dirs=(pdir,),
                disabled_ids=("acme.dup",),
            )
            dup_rec = h.status("acme.dup")
            assert dup_rec is not None
            self.assertEqual(dup_rec.state, "disabled")
            self.assertEqual(dup_rec.source, "dir:a_first")
            self.assertIsNotNone(h.status("acme.dup@dir:b_second"))
            self.assertIsNotNone(h.status("zip:acme.fix"))

            # Replace corrupt acme.fix.zip with a valid archive and reload -> stale zip:acme.fix pruned.
            with zipfile.ZipFile(fix_zip, "w") as zf:
                zf.writestr(
                    "plugin.toml",
                    '[plugin]\nid = "acme.fix"\nname = "Fix"\nversion = "1.0.0"\n'
                    'api_version = "1.0"\nentrypoint = "mod:create_plugin"\n',
                )
                zf.writestr(
                    "mod.py",
                    "from tools.can_dashboard.plugins.api import PluginManifest\n"
                    "class P:\n"
                    "    manifest = PluginManifest(plugin_id='acme.fix', name='Fix', version='1.0.0')\n"
                    "    def register_core(self, ctx): pass\n"
                    "def create_plugin(): return P()\n",
                )
            h.load_core(include_entry_points=False, plugin_dirs=(pdir,), disabled_ids=("acme.dup",))
            self.assertEqual(h.status("acme.fix").state, "loaded")
            self.assertIsNone(h.status("zip:acme.fix"))

            # 5) sdk.install_plugin_package rejects nested src inside target_dir and rolls back
            #    cleanly if cross-format alt cleanup fails.
            target_dir = root / "install_target"
            nested_src = target_dir / "acme.nested" / "sub"
            nested_src.mkdir(parents=True)
            (nested_src / "plugin.toml").write_text(
                '[plugin]\nid = "acme.nested"\nname = "Nested"\nversion = "1.0.0"\n'
                'api_version = "1.0"\nentrypoint = "m:create_plugin"\n',
                encoding="utf-8",
            )
            (nested_src / "m.py").write_text("x = 1\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                install_plugin_package(nested_src, target_dir, overwrite=True)
            self.assertTrue(nested_src.exists())

            ext_dir = root / "ext_cross"
            ext_dir.mkdir()
            (ext_dir / "plugin.toml").write_text(
                '[plugin]\nid = "acme.cross"\nname = "Cross"\nversion = "1.0.0"\n'
                'api_version = "1.0"\nentrypoint = "m:create_plugin"\n',
                encoding="utf-8",
            )
            (ext_dir / "m.py").write_text("x = 1\n", encoding="utf-8")
            ext_zip = root / "ext_cross.zip"
            with zipfile.ZipFile(ext_zip, "w") as zf:
                zf.writestr("plugin.toml", (ext_dir / "plugin.toml").read_text(encoding="utf-8"))
                zf.writestr("m.py", "x = 1\n")
            installed_dir, _ = install_plugin_package(ext_dir, target_dir)
            self.assertTrue(installed_dir.is_dir())
            orig_remove = __import__(
                "tools.can_dashboard.plugins.sdk", fromlist=["_remove_path_entry"]
            )._remove_path_entry

            def _fail_only_alt_backup(path: Path) -> None:
                if ".plugin_alt_backup_" in Path(path).name:
                    raise PermissionError("locked")
                orig_remove(path)

            with mock.patch(
                "tools.can_dashboard.plugins.sdk._remove_path_entry",
                side_effect=_fail_only_alt_backup,
            ):
                with self.assertRaises(PermissionError):
                    install_plugin_package(ext_zip, target_dir, overwrite=True)
            # Rollback must leave only the original directory, not both .zip and dir.
            self.assertTrue(installed_dir.is_dir())
            self.assertFalse((target_dir / "acme.cross.zip").exists())

            # 6) Neutral apply_hero_keys preserves keys; CAN tap does NOT double-record on
            #    source_state != 'connected', does NOT emit out-of-band MLG rows for
            #    TelemetryMlgRecorder, and unregister_can_protocol_tap preserves replay values.
            ctrl = DashboardController(
                schema=None,
                watch_catalog=None,
                settings_path=root / "neutral_r3" / "settings.json",
                plugin_host=create_plugin_host(include_vq_defaults=False),
            )
            try:
                ctrl.apply_hero_keys(["rpm", "coolant_temp_c"])
                self.assertEqual(ctrl.settings.hero, ("rpm", "coolant_temp_c"))

                tap_param = ProtocolParameter(
                    param_id="eng.rpm",
                    key="dbc:eng.rpm",
                    label="RPM",
                    unit="rpm",
                    logparam="dbc:eng.rpm",
                )
                ctrl.register_can_protocol_tap(
                    "dbc_can",
                    lambda frame, now: ProtocolSample(
                        protocol_id="dbc_can",
                        timestamp=now,
                        values={"dbc:eng.rpm": 2500.0},
                        logparam_values={"dbc:eng.rpm": 2500.0},
                    ),
                    (tap_param,),
                )
                recorded_csv: list[tuple[object, float]] = []
                ctrl.source_state = "stopped"
                ctrl.recorder = object()  # type: ignore[assignment]
                origin = Origin("source", 1, ctrl.generation)
                port = ctrl.inbox.producer(origin)
                port.post(
                    FrameRecord(
                        timestamp=1.0,
                        arbitration_id=0x123,
                        data=b"\x01\x02\x03\x04\x05\x06\x07\x08",
                        is_extended_id=False,
                    )
                )
                ctrl.pump_step(
                    on_record_snapshot=lambda item, now: recorded_csv.append((item, now)),
                )
                # Exactly ONE call via on_record_snapshot (no duplicate record_snapshot(None, ts)).
                self.assertEqual(len(recorded_csv), 1)
                self.assertIsInstance(recorded_csv[0][0], FrameRecord)

                # With an MLG recorder, passive tap frames must NOT emit out-of-band MLG rows.
                recorded_mlg: list[tuple[object, float]] = []
                ctrl.recorder = mock.create_autospec(TelemetryMlgRecorder, instance=True)
                port.post(
                    FrameRecord(
                        timestamp=2.0,
                        arbitration_id=0x123,
                        data=b"\x01\x02\x03\x04\x05\x06\x07\x08",
                        is_extended_id=False,
                    )
                )
                ctrl.pump_step(
                    on_record_snapshot=lambda item, now: recorded_mlg.append((item, now)),
                )
                self.assertEqual(recorded_mlg, [])
                ctrl.recorder = None

                # Unregistering a tap while replay values are present preserves replay values.
                ctrl._replay_channel_defs["replay:afr"] = mock.MagicMock()
                ctrl.model.update_protocol_values({"replay:afr": 14.7}, now=3.0)
                ctrl.unregister_can_protocol_tap("dbc_can")
                self.assertAlmostEqual(ctrl.model.protocol_values["replay:afr"], 14.7)
                self.assertNotIn("dbc:eng.rpm", ctrl.model.protocol_values)

                # 7) DbcCanPlugin._attach_live_tap unregisters stale tap when loading signal-less DBC.
                import types

                dbc_pl = DbcCanPlugin()
                fake_win = types.SimpleNamespace(controller=ctrl)
                dbc_pl.protocol.add_dbc_text(
                    'BO_ 256 MSG1: 8 ECU\n SG_ Sig1 : 0|8@1+ (1,0) [0|255] "" Vector__XXX\n'
                )
                dbc_pl._attach_live_tap(fake_win)
                self.assertIn("dbc:msg1.sig1", ctrl.catalog)
                dbc_pl.protocol.clear_dbc()
                dbc_pl.protocol.add_dbc_text("BO_ 256 EMPTY_MSG: 8 ECU\n")
                dbc_pl._attach_live_tap(fake_win)
                self.assertNotIn("dbc:msg1.sig1", ctrl.catalog)
            finally:
                ctrl.close(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
