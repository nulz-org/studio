"""Shared dummy plugin and provider implementations for plugin host tests."""

from __future__ import annotations

from typing import Any

from nulz.events import EventRecord
from nulz.extensions import (
    DockSpec,
    MenuContribution,
    MenuItemSpec,
    SettingsSectionSpec,
    StatusPillSpec,
    ToolBarItemSpec,
    WidgetTypeSpec,
)
from nulz.plugins import (
    PLUGIN_API_VERSION,
    AxisBindingRule,
    DiagnosticsExtensionProvider,
    EventRule,
    EventRuleProvider,
    FlashResult,
    McpExtensionProvider,
    PluginContext,
    PluginManifest,
    PresetProvider,
    UiPluginContext,
)
from nulz.protocols.base import (
    ProtocolCapabilities,
    ProtocolParameter,
    ProtocolProvider,
    ProtocolSample,
    ProtocolSession,
)
from nulz.transport.base import (
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportProvider,
)
from nulz.virtuals import VirtualParam
from nulz.workspace import SessionPreset, TabSpec, Workspace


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
        return ProtocolSample(
            protocol_id=self.protocol_id, timestamp=0.0, values={"dummy:rpm": 1000.0}
        )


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

    def write_rom(
        self, connection, image: bytes, *, confirmed: bool = False, on_progress=None
    ) -> FlashResult:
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

    def supports_rom(self, rom_def: Any) -> bool:
        del rom_def
        return True

    def create_manager(self, session: Any, controller: Any, **kwargs: Any) -> Any:
        del session, controller, kwargs
        return object()

    def read_live_table(self, connection: Any, table_id: str) -> bytes:
        del connection, table_id
        return b"\x01\x02"

    def write_live_table(
        self, connection: Any, table_id: str, payload: bytes, *, confirmed: bool = False
    ) -> bool:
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
