"""Built-in neutral core plugin and default PluginHost factory."""

from __future__ import annotations

from pathlib import Path
from typing import Iterable, Sequence

from tools.can_dashboard.formats.providers import builtin_log_format_providers
from tools.can_dashboard.plugins.api import (
    PLUGIN_API_VERSION,
    PluginManifest,
)
from tools.can_dashboard.plugins.dbc_can import DbcCanPlugin
from tools.can_dashboard.plugins.flashers import (
    HitachiCanFlashPlugin,
    NisprogFlashPlugin,
    UdsFlashPlugin,
)
from tools.can_dashboard.plugins.nissan_tcm import NissanTcmPlugin
from tools.can_dashboard.plugins.host import PluginContext, PluginHost
from tools.can_dashboard.plugins.vq_hr import (
    KNOCK_RETARD_THRESHOLD_DEG,
    VQ_QH0_AXIS_RULES,
    VqDataPack,
    VqEventRuleProvider,
    VqHrPlugin,
    VqMcpExtensionProvider,
    VqPresetProvider,
)
from tools.can_dashboard.protocols.obd2 import Obd2Protocol
from tools.can_dashboard.protocols.ssm import SsmProtocol
from tools.can_dashboard.protocols.uds import NissanNcsProtocol, UdsProtocol
from tools.can_dashboard.rom.checksums import (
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


# Backwards-compatible alias for the standalone VQ HR reference plugin.
BuiltinVqDefaultsPlugin = VqHrPlugin


def create_plugin_host(
    *,
    include_vq_defaults: bool = True,
    include_dbc: bool = True,
    include_flashers: bool = True,
    include_entry_points: bool = False,
    plugin_dirs: Sequence[Path | str] = (),
    disabled_ids: Iterable[str] = (),
    vq_data_pack: VqDataPack | None = None,
) -> PluginHost:
    """Create and load a fresh ``PluginHost`` with core (and optional VQ HR / DBC / flasher) plugins."""
    host = PluginHost()
    host.register_builtin(BuiltinCorePlugin())
    if include_vq_defaults:
        host.register_builtin(VqHrPlugin(data_pack=vq_data_pack))
    if include_dbc:
        host.register_builtin(DbcCanPlugin())
    if include_flashers:
        host.register_builtin(HitachiCanFlashPlugin())
        host.register_builtin(NissanTcmPlugin())
        host.register_builtin(NisprogFlashPlugin())
        host.register_builtin(UdsFlashPlugin())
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


__all__ = [
    "BuiltinCorePlugin",
    "BuiltinVqDefaultsPlugin",
    "DbcCanPlugin",
    "HitachiCanFlashPlugin",
    "KNOCK_RETARD_THRESHOLD_DEG",
    "NissanTcmPlugin",
    "NisprogFlashPlugin",
    "UdsFlashPlugin",
    "VQ_QH0_AXIS_RULES",
    "VqEventRuleProvider",
    "VqHrPlugin",
    "VqMcpExtensionProvider",
    "VqPresetProvider",
    "create_plugin_host",
    "default_plugin_host",
]
