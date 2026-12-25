"""Built-in neutral core plugin and default PluginHost factory."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

from nulz.brand import PLUGIN_ENTRYPOINT_GROUP
from nulz.formats.providers import builtin_log_format_providers
from nulz.plugins.api import (
    PLUGIN_API_VERSION,
    PluginManifest,
)
from nulz.plugins.catalog_recovery import recover_interrupted_plugin_swaps
from nulz.plugins.dbc_can import DbcCanPlugin
from nulz.plugins.flashers import UdsFlashPlugin
from nulz.plugins.host import CORE_PLUGIN_ID, PluginContext, PluginHost
from nulz.plugins.subaru import SubaruPlugin
from nulz.protocols.obd2 import Obd2Protocol
from nulz.protocols.uds import UdsProtocol
from nulz.rom.providers import NativeJsonProvider
from nulz.rom.romraider_xml import RomRaiderXmlProvider
from nulz.transport.external_sensors import ExternalSensorTransport
from nulz.transport.gs_usb import GsUsbTransport
from nulz.transport.j2534 import J2534Transport
from nulz.transport.python_can import PythonCanTransport
from nulz.transport.serial_kline import SerialKlineTransport
from nulz.transport.sm2 import Sm2Transport


class BuiltinCorePlugin:
    """Registers universal transports, protocols, log formats, and ROM loaders."""

    manifest = PluginManifest(
        plugin_id=CORE_PLUGIN_ID,
        name="Workbench Core Providers",
        version="1.0.0",
        api_version=PLUGIN_API_VERSION,
        description=(
            "Built-in universal transports, standard diagnostic protocols "
            "(OBD-II, UDS), log formats, and ROM definition loaders."
        ),
        author="nulz",
        capabilities=("transport", "protocol", "log_format", "rom_format"),
        builtin=True,
        source="builtin",
        default_enabled=True,
    )

    def register_core(self, ctx: PluginContext) -> None:
        for transport in (
            PythonCanTransport(),
            GsUsbTransport(),
            Sm2Transport(),
            J2534Transport(),
            SerialKlineTransport(),
            ExternalSensorTransport(),
        ):
            ctx.register_transport(transport)

        for protocol in (
            Obd2Protocol(),
            UdsProtocol(),
        ):
            ctx.register_protocol(protocol)

        for log_fmt in builtin_log_format_providers():
            ctx.register_log_format(log_fmt)

        ctx.register_rom_format(NativeJsonProvider())
        ctx.register_rom_format(RomRaiderXmlProvider())


def create_plugin_host(  # noqa: PLR0913
    *,
    include_dbc: bool = True,
    include_flashers: bool = True,
    include_subaru: bool = True,
    include_entry_points: bool = True,
    plugin_dirs: Sequence[Path | str] = (),
    disabled_ids: Iterable[str] = (),
    enabled_ids: Iterable[str] = (),
) -> PluginHost:
    """Create and load a fresh ``PluginHost`` with core and optional built-in plugins."""
    host = PluginHost(entry_point_group=PLUGIN_ENTRYPOINT_GROUP)
    host.register_builtin(BuiltinCorePlugin())
    if include_dbc:
        host.register_builtin(DbcCanPlugin())
    if include_flashers:
        host.register_builtin(UdsFlashPlugin())
    if include_subaru:
        host.register_builtin(SubaruPlugin())
    for raw_dir in plugin_dirs:
        recover_interrupted_plugin_swaps(Path(raw_dir))
    host.load_core(
        include_entry_points=include_entry_points,
        plugin_dirs=plugin_dirs,
        disabled_ids=disabled_ids,
        enabled_ids=enabled_ids,
    )
    return host


_DEFAULT_HOST_SLOT: list[PluginHost] = []


def default_plugin_host() -> PluginHost:
    """Return the process-wide default ``PluginHost`` initialized with built-in plugins."""
    if not _DEFAULT_HOST_SLOT:
        _DEFAULT_HOST_SLOT.append(create_plugin_host())
    return _DEFAULT_HOST_SLOT[0]


__all__ = [
    "BuiltinCorePlugin",
    "DbcCanPlugin",
    "SubaruPlugin",
    "UdsFlashPlugin",
    "create_plugin_host",
    "default_plugin_host",
]
