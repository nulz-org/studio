"""Built-in core and transitional VQ HR plugins registered through public Plugin API contracts."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from tools.can_dashboard.events import EventRecord
from tools.can_dashboard.formats.providers import builtin_log_format_providers
from tools.can_dashboard.plugins.api import (
    PLUGIN_API_VERSION,
    AxisBindingRule,
    EventRule,
    EventRuleProvider,
    McpExtensionProvider,
    PluginManifest,
    PresetProvider,
)
from tools.can_dashboard.plugins.host import PluginContext, PluginHost
from tools.can_dashboard.protocols.obd2 import Obd2Protocol
from tools.can_dashboard.protocols.ssm import SsmProtocol
from tools.can_dashboard.protocols.uds import NissanNcsProtocol, UdsProtocol
from tools.can_dashboard.rom.checksums import (
    HitachiSh705xChecksumProvider,
    NissanXmlChecksumProvider,
    Subaru16BitChecksumProvider,
    Subaru32BitDensoChecksumProvider,
)
from tools.can_dashboard.rom.providers import NativeJsonProvider
from tools.can_dashboard.rom.romraider_xml import RomRaiderXmlProvider
from tools.can_dashboard.transport.external_sensors import ExternalSensorTransport
from tools.can_dashboard.transport.j2534 import J2534Transport
from tools.can_dashboard.transport.python_can import PythonCanTransport
from tools.can_dashboard.transport.serial_kline import SerialKlineTransport
from tools.can_dashboard.virtuals import VirtualParam
from tools.can_dashboard.workspace import SessionPreset

KNOCK_RETARD_THRESHOLD_DEG = 1e-4


# ---------------------------------------------------------------------------
# Generic built-in workbench core plugin (zero VQ/Nissan assumptions)
# ---------------------------------------------------------------------------


class BuiltinCorePlugin:
    """Registers protocol-agnostic transports, protocols, log formats, and ROM formats."""

    manifest = PluginManifest(
        plugin_id="core.workbench",
        name="Workbench Core Providers",
        version="1.0.0",
        api_version=PLUGIN_API_VERSION,
        description="Built-in generic transports, diagnostic protocols, log formats, and ROM loaders.",
        capabilities=("transport", "protocol", "log_format", "rom_format", "checksum"),
        builtin=True,
        source="builtin",
    )

    def register_core(self, ctx: PluginContext) -> None:
        for transport in (
            PythonCanTransport(),
            J2534Transport(),
            SerialKlineTransport(),
            ExternalSensorTransport(),
        ):
            ctx.register_transport(transport)

        for protocol in (
            Obd2Protocol(),
            UdsProtocol(),
            SsmProtocol(),
            NissanNcsProtocol(),
        ):
            ctx.register_protocol(protocol)

        for log_fmt in builtin_log_format_providers():
            ctx.register_log_format(log_fmt)

        ctx.register_rom_format(NativeJsonProvider())
        ctx.register_rom_format(RomRaiderXmlProvider())

        for checksum in (
            NissanXmlChecksumProvider(),
            Subaru32BitDensoChecksumProvider(),
            Subaru16BitChecksumProvider(),
        ):
            ctx.register_checksum(checksum)


# ---------------------------------------------------------------------------
# Transitional VQ HR plugin (migrates to standalone vq_hr plugin in Phase 1B)
# ---------------------------------------------------------------------------


class _VqKnockEventRule(EventRule):
    rule_id = "vq_hr.knock"
    event_kinds = ("Knock",)

    def __init__(self) -> None:
        self._active: bool | None = None

    def reset(self) -> None:
        self._active = None

    def observe(self, time_s: float, model: Any) -> tuple[EventRecord, ...]:
        knock_count = model.value("knock_count_latched")
        knock_timing = model.value("knock_timing_state")
        has_signal = (
            isinstance(knock_count, (int, float)) and math.isfinite(knock_count)
        ) or (
            isinstance(knock_timing, (int, float)) and math.isfinite(knock_timing)
        )
        if not has_signal:
            return ()
        active = (
            isinstance(knock_count, (int, float))
            and math.isfinite(knock_count)
            and knock_count > 0
        ) or (
            isinstance(knock_timing, (int, float))
            and math.isfinite(knock_timing)
            and knock_timing < -KNOCK_RETARD_THRESHOLD_DEG
        )
        if self._active is None:
            self._active = active
            return ()
        if active != self._active:
            self._active = active
            return (
                EventRecord(
                    time=time_s,
                    kind="Knock",
                    label="Knock retard begins" if active else "Knock retard ends",
                    source="auto",
                ),
            )
        return ()


class _VqSelectedMapEventRule(EventRule):
    rule_id = "vq_hr.selected_map"
    event_kinds = ("MAP",)

    def __init__(self) -> None:
        self._selected_map: int | None = None

    def reset(self) -> None:
        self._selected_map = None

    def observe(self, time_s: float, model: Any) -> tuple[EventRecord, ...]:
        selected_map = getattr(model, "selected_map", None)
        if not isinstance(selected_map, int):
            return ()
        if self._selected_map is None:
            self._selected_map = selected_map
            return ()
        if selected_map != self._selected_map:
            previous = self._selected_map
            self._selected_map = selected_map
            return (
                EventRecord(
                    time=time_s,
                    kind="MAP",
                    label=f"MAP {previous} to MAP {selected_map}",
                    source="auto",
                ),
            )
        return ()


class _VqLaunchControlEventRule(EventRule):
    rule_id = "vq_hr.launch_control"
    event_kinds = ("Launch Control",)

    def __init__(self) -> None:
        self._phase: str | None = None

    def reset(self) -> None:
        self._phase = None

    def observe(self, time_s: float, model: Any) -> tuple[EventRecord, ...]:
        phase = model.value("rolling_launch_phase")
        if not isinstance(phase, str) or not phase:
            return ()
        normalized = phase.strip().upper()
        if self._phase is None:
            self._phase = normalized
            return ()
        if normalized != self._phase:
            self._phase = normalized
            return (
                EventRecord(
                    time=time_s,
                    kind="Launch Control",
                    label=f"Launch Control {normalized.lower()}",
                    source="auto",
                ),
            )
        return ()


class VqEventRuleProvider(EventRuleProvider):
    """VQ HR auto-event detector rules (Knock, MAP switch, Launch Control)."""

    provider_id = "vq_hr.events"
    display_name = "VQ HR Auto-Event Rules"
    event_kinds = ("Knock", "MAP", "Launch Control")

    def create_rules(self) -> tuple[EventRule, ...]:
        return (
            _VqKnockEventRule(),
            _VqSelectedMapEventRule(),
            _VqLaunchControlEventRule(),
        )


class VqPresetProvider(PresetProvider):
    """VQ HR starter workspace preset, default virtuals, descriptions, and aliases."""

    provider_id = "vq_hr.presets"
    display_name = "VQ HR Workspace Presets"
    default_preset_id = "vq-hr-standard"

    def presets(self) -> tuple[SessionPreset, ...]:
        from tools.can_dashboard import presets as vq_presets

        return (vq_presets.builtin_preset(),)

    def default_virtuals(self) -> tuple[VirtualParam, ...]:
        from tools.can_dashboard import presets as vq_presets

        return vq_presets.default_virtuals()

    def channel_descriptions(self) -> Mapping[str, str]:
        from tools.can_dashboard import descriptions as vq_descriptions

        return vq_descriptions.CHANNEL_DESCRIPTIONS

    def channel_aliases(self) -> Mapping[str, str]:
        from tools.can_dashboard import channels as dashboard_channels

        return dashboard_channels.EXPLICIT_ALIASES


class VqMcpExtensionProvider(McpExtensionProvider):
    """VQ HR MCP repo proxies (vq_kb, vq_consult) and domain prompt fragment."""

    extension_id = "vq_hr.mcp"
    display_name = "VQ HR Repository & Calibration Context"

    def build_readonly_servers(self, agent_settings: Any) -> Mapping[str, Any]:
        from tools.can_dashboard.mcp.repo_proxy import (
            build_optional_repo_servers,
            detect_repo_root,
        )

        root = detect_repo_root(getattr(agent_settings, "repo_root", ""))
        return build_optional_repo_servers(
            root,
            expose_vq_kb=bool(getattr(agent_settings, "expose_vq_kb", True)),
            expose_vq_consult=bool(getattr(agent_settings, "expose_vq_consult", True)),
        )

    def system_prompt_fragment(self, agent_settings: Any = None) -> str:
        del agent_settings
        return (
            "Active vehicle profile: Hitachi SH7058/SH7059 ROM calibration and "
            "CAN Telemetry v3 for Nissan/Infiniti VQ HR engines. "
            "Never claim an image was flashed; flashing to hardware still requires "
            "`make preflash` qualification."
        )


VQ_QH0_AXIS_RULES: tuple[AxisBindingRule, ...] = (
    AxisBindingRule(
        rule_id="vq_hr.qh0_flow_qty_pct",
        channel_key="alpha_n_flow",
        units_all=("qh0 flow quantity", "%"),
        scale_expr="100 / 256",
        priority=10,
    ),
    AxisBindingRule(
        rule_id="vq_hr.qh0_flow_qty_raw",
        channel_key="alpha_n_flow",
        units_all=("qh0 flow quantity",),
        scale_expr="1",
        priority=20,
    ),
    AxisBindingRule(
        rule_id="vq_hr.qh0_flow_pot_pct",
        channel_key="request_flow",
        units_all=("qh0 flow potential", "%"),
        scale_expr="100 / 65536",
        priority=10,
    ),
    AxisBindingRule(
        rule_id="vq_hr.qh0_flow_pot_raw",
        channel_key="request_flow",
        units_all=("qh0 flow potential",),
        scale_expr="1",
        priority=20,
    ),
)


class BuiltinVqDefaultsPlugin:
    """Transitional built-in VQ HR plugin registered strictly via public PluginContext."""

    manifest = PluginManifest(
        plugin_id="vq_hr.builtin",
        name="VQ HR Built-in Profile",
        version="1.0.0",
        api_version=PLUGIN_API_VERSION,
        description="Hitachi SH705x checksums, QH0 tracker bindings, VQ event rules, presets, and repo MCP proxies.",
        capabilities=("checksum", "axis_binding", "event_rule", "preset", "mcp_extension"),
        builtin=True,
        source="builtin",
    )

    def register_core(self, ctx: PluginContext) -> None:
        ctx.register_checksum(HitachiSh705xChecksumProvider())
        for rule in VQ_QH0_AXIS_RULES:
            ctx.register_axis_binding(rule)
        ctx.register_event_rule(VqEventRuleProvider())
        ctx.register_preset(VqPresetProvider())
        ctx.register_mcp_extension(VqMcpExtensionProvider())


def create_plugin_host(
    *,
    include_vq_defaults: bool = True,
    include_entry_points: bool = False,
    plugin_dirs: Sequence[Path | str] = (),
    disabled_ids: Iterable[str] = (),
) -> PluginHost:
    """Create and load a fresh ``PluginHost`` with core (and optional VQ) built-in plugins."""
    host = PluginHost()
    host.register_builtin(BuiltinCorePlugin())
    if include_vq_defaults:
        host.register_builtin(BuiltinVqDefaultsPlugin())
    host.load_core(
        include_entry_points=include_entry_points,
        plugin_dirs=plugin_dirs,
        disabled_ids=disabled_ids,
    )
    return host


_DEFAULT_HOST: PluginHost | None = None


def default_plugin_host() -> PluginHost:
    """Return the process-wide default ``PluginHost`` initialized with built-in plugins."""
    global _DEFAULT_HOST
    if _DEFAULT_HOST is None:
        _DEFAULT_HOST = create_plugin_host(include_vq_defaults=True, include_entry_points=False)
    return _DEFAULT_HOST
