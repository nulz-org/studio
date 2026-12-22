"""SAE J2534-1 (04.04) PassThru TransportProvider (OpenPort 2.0, SM2PRO, Mongoose, etc.).

Supports Windows PassThru registry discovery (``PassThruSupport.04.04`` and
``WOW6432Node\\PassThruSupport.04.04``), raw CAN (``CAN``), hardware ISO-TP
(``ISO15765``), and K-Line (``ISO9141`` / ``ISO14230``), with full dependency
injection for deterministic cross-platform unit testing.
"""

from __future__ import annotations

import contextlib
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz.model import DEFAULT_BITRATE
from nulz.transport.base import (
    DiscoveredDevice,
    TransportCapabilities,
    TransportConfig,
    TransportOptionSpec,
    TransportProvider,
)
from nulz.transport.j2534_api import _CtypesJ2534Api, _SubprocessJ2534Api
from nulz.transport.j2534_connection import J2534Connection
from nulz.transport.j2534_defs import (
    J2534_BLOCK_FILTER,
    J2534_BRIDGE_EXE_NAME,
    J2534_CAN_29BIT_ID,
    J2534_CFG_DATA_RATE,
    J2534_CFG_LOOPBACK,
    J2534_CFG_P1_MAX,
    J2534_CFG_P3_MIN,
    J2534_CFG_P4_MIN,
    J2534_ERR_BUFFER_EMPTY,
    J2534_ERR_BUFFER_FULL,
    J2534_ERR_BUFFER_OVERFLOW,
    J2534_ERR_CHANNEL_IN_USE,
    J2534_ERR_DEVICE_IN_USE,
    J2534_ERR_DEVICE_NOT_CONNECTED,
    J2534_ERR_EXCEEDED_LIMIT,
    J2534_ERR_FAILED,
    J2534_ERR_INVALID_CHANNEL_ID,
    J2534_ERR_INVALID_FILTER_ID,
    J2534_ERR_INVALID_FLAGS,
    J2534_ERR_INVALID_IOCTL_ID,
    J2534_ERR_INVALID_IOCTL_VALUE,
    J2534_ERR_INVALID_MSG,
    J2534_ERR_INVALID_MSG_ID,
    J2534_ERR_INVALID_PROTOCOL_ID,
    J2534_ERR_INVALID_TIME_INTERVAL,
    J2534_ERR_MSG_PROTOCOL_ID,
    J2534_ERR_NO_FLOW_CONTROL,
    J2534_ERR_NOT_SUPPORTED,
    J2534_ERR_NULL_PARAMETER,
    J2534_ERR_PIN_INVALID,
    J2534_ERR_TIMEOUT,
    J2534_ERROR_NAMES,
    J2534_FLOW_CONTROL_FILTER,
    J2534_IOCTL_CLEAR_FUNCT_MSG_LOOKUP_TABLE,
    J2534_IOCTL_CLEAR_MSG_FILTERS,
    J2534_IOCTL_CLEAR_PERIODIC_MSGS,
    J2534_IOCTL_CLEAR_RX_BUFFER,
    J2534_IOCTL_CLEAR_TX_BUFFER,
    J2534_IOCTL_FAST_INIT,
    J2534_IOCTL_FIVE_BAUD_INIT,
    J2534_IOCTL_GET_CONFIG,
    J2534_IOCTL_READ_PROG_VOLTAGE,
    J2534_IOCTL_READ_VBATT,
    J2534_IOCTL_SET_CONFIG,
    J2534_ISO9141_NO_CHECKSUM,
    J2534_ISO15765_ADDR_TYPE,
    J2534_ISO15765_FRAME_PAD,
    J2534_KLINE_DEFAULT_BAUDRATE,
    J2534_PASS_FILTER,
    J2534_PROTOCOL_CAN,
    J2534_PROTOCOL_ISO9141,
    J2534_PROTOCOL_ISO14230,
    J2534_PROTOCOL_ISO15765,
    J2534_PROTOCOL_J1850PWM,
    J2534_PROTOCOL_J1850VPW,
    J2534_PROTOCOL_NAMES,
    J2534_RX_IGNORE_MASK,
    J2534_START_OF_MESSAGE,
    J2534_STATUS_NOERROR,
    J2534_TX_INDICATION,
    J2534_TX_MSG_TYPE,
    PASSTHRU_MSG,
    PASSTHRU_REGISTRY_ROOTS,
    SBYTE_ARRAY,
    SCONFIG,
    SCONFIG_LIST,
    J2534DeviceInfo,
    J2534Error,
    _parse_registry_entry,
    _process_bitness,
    _read_windows_passthru_registry,
    _resolve_j2534_dll_path,
    _resolve_j2534_protocol,
    read_pe_bitness,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping


def find_j2534_bridge_x86() -> Path | None:
    """Locate the bundled 32-bit Windows J2534 PassThru bridge executable, if present."""
    env_override = os.environ.get("NULZ_J2534_BRIDGE_X86", "").strip()
    if env_override:
        cand = Path(env_override)
        return cand if cand.is_file() else None

    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        mp = Path(str(meipass))
        candidates.append(mp / "nulz" / "transport" / J2534_BRIDGE_EXE_NAME)
        candidates.append(mp / J2534_BRIDGE_EXE_NAME)

    with contextlib.suppress(OSError):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / J2534_BRIDGE_EXE_NAME)
        candidates.append(exe_dir / "_internal" / "nulz" / "transport" / J2534_BRIDGE_EXE_NAME)

    here = Path(__file__).resolve().parent
    candidates.append(here / "j2534_bridge" / J2534_BRIDGE_EXE_NAME)
    candidates.append(here / J2534_BRIDGE_EXE_NAME)

    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def discover_j2534_devices(
    *,
    registry_reader: Callable[[], list[tuple[str, str, Mapping[str, Any]]]] | None = None,
    check_bitness: bool = True,
    allow_bridged_32bit: bool | None = None,
) -> list[J2534DeviceInfo]:
    """Discover installed SAE J2534-1 (04.04) PassThru drivers from the Windows registry."""
    reader = registry_reader or _read_windows_passthru_registry
    proc_bits = _process_bitness()
    can_bridge_32 = (
        find_j2534_bridge_x86() is not None
        if allow_bridged_32bit is None
        else bool(allow_bridged_32bit)
    )
    devices: list[J2534DeviceInfo] = []
    seen_libs: set[tuple[str, str]] = set()
    for root, sub_name, values in reader():
        info = _parse_registry_entry(sub_name, values, root)
        if info is None:
            continue
        pe_bits = read_pe_bitness(info.function_library)
        eff_bits = pe_bits if pe_bits is not None else info.bitness
        if (
            check_bitness
            and eff_bits is not None
            and eff_bits != proc_bits
            and not (proc_bits == 64 and eff_bits == 32 and can_bridge_32)
        ):
            continue
        if eff_bits != info.bitness:
            info = J2534DeviceInfo(
                name=info.name,
                vendor=info.vendor,
                function_library=info.function_library,
                protocols=info.protocols,
                registry_key=info.registry_key,
                bitness=eff_bits,
            )
        dedup_key = (info.name.lower(), info.function_library.lower())
        if dedup_key in seen_libs:
            continue
        seen_libs.add(dedup_key)
        devices.append(info)
    return devices


def _default_j2534_api_loader(dll_path: str) -> Any:  # noqa: ANN401
    """Load a PassThru DLL in-process when bitness matches, or via 32-bit bridge on Win64."""
    resolved = _resolve_j2534_dll_path(dll_path)
    dll_bits = read_pe_bitness(resolved)
    proc_bits = _process_bitness()
    if dll_bits == 32 and proc_bits == 64:
        return _SubprocessJ2534Api(resolved, bridge_finder=find_j2534_bridge_x86)
    return _CtypesJ2534Api(resolved)


class J2534Transport(TransportProvider):
    """SAE J2534-1 (04.04) PassThru TransportProvider."""

    provider_id: str = "j2534"
    display_name: str = "J2534 PassThru (OpenPort 2.0 / SM2PRO / Mongoose)"
    kind = "can"
    capabilities = TransportCapabilities(
        can_frames=True,
        raw_tx=True,
        listen_only=False,
        isotp_native=True,
        kline_bytes=True,
    )

    def __init__(
        self,
        *,
        registry_reader: Callable[[], list[tuple[str, str, Mapping[str, Any]]]] | None = None,
        dll_loader: Callable[[str], Any] | None = None,
        allow_bridged_32bit: bool | None = None,
    ) -> None:
        self._registry_reader = registry_reader
        self._dll_loader = dll_loader
        self._allow_bridged_32bit = allow_bridged_32bit

    def supported_interfaces(self) -> tuple[str, ...]:
        return ("can", "iso15765", "iso9141", "iso14230")

    def live_can_interfaces(self) -> tuple[str, ...]:
        return ("can",)

    def default_config(self) -> TransportConfig:
        return TransportConfig(
            provider_id=self.provider_id,
            interface="can",
            channel="",
            bitrate=DEFAULT_BITRATE,
            listen_only=False,
            protocol="can",
        )

    def option_specs(self) -> tuple[TransportOptionSpec, ...]:
        return (
            TransportOptionSpec(
                key="interface",
                label="Protocol",
                option_type="choice",
                default="can",
                choices=(
                    ("CAN (Raw + Shared ISO-TP)", "can"),
                    ("ISO15765 (Hardware ISO-TP)", "iso15765"),
                    ("ISO9141 (K-Line / SSM)", "iso9141"),
                    ("ISO14230 (KWP2000)", "iso14230"),
                ),
                description="J2534 PassThru protocol channel",
            ),
            TransportOptionSpec(
                key="channel",
                label="PassThru DLL",
                option_type="text",
                default="",
                placeholder=r"C:\Windows\SysWOW64\op20pt32.dll",
                description="Path to the vendor PassThru 04.04 DLL",
            ),
            TransportOptionSpec(
                key="bitrate",
                label="Bitrate / Baud",
                option_type="choice",
                default=DEFAULT_BITRATE,
                choices=(
                    ("500 kbit/s (CAN)", 500_000),
                    ("250 kbit/s (CAN)", 250_000),
                    ("10400 baud (ISO9141/KWP)", 10_400),
                    ("4800 baud (SSM K-Line)", 4_800),
                ),
                description="Bus bit rate or K-Line baud rate",
            ),
        )

    def is_available(self) -> tuple[bool, str]:
        if self._dll_loader is not None or self._registry_reader is not None:
            return True, "J2534 PassThru (custom backend)"
        if sys.platform != "win32":
            return False, "J2534 PassThru DLLs require Windows (win32)"
        proc_bits = _process_bitness()
        if proc_bits == 64 and find_j2534_bridge_x86() is not None:
            return True, "Windows J2534 PassThru (64-bit + 32-bit bridge)"
        return True, f"Windows J2534 PassThru ({proc_bits}-bit)"

    def discover(self) -> list[DiscoveredDevice]:
        devices = discover_j2534_devices(
            registry_reader=self._registry_reader,
            allow_bridged_32bit=self._allow_bridged_32bit,
        )
        proc_bits = _process_bitness()
        out: list[DiscoveredDevice] = []
        for dev in devices:
            hint = (
                "can" if "can" in dev.protocols else (dev.protocols[0] if dev.protocols else "can")
            )
            vendor_suffix = f" ({dev.vendor})" if dev.vendor else ""
            bits_suffix = f" [{dev.bitness}-bit]" if dev.bitness in (32, 64) else ""
            out.append(
                DiscoveredDevice(
                    provider_id=self.provider_id,
                    interface=hint,
                    channel=dev.function_library,
                    label=f"J2534: {dev.name}{vendor_suffix}{bits_suffix}",
                    protocol_hint=hint,
                    details={
                        "name": dev.name,
                        "vendor": dev.vendor,
                        "function_library": dev.function_library,
                        "protocols": list(dev.protocols),
                        "registry_key": dev.registry_key,
                        "bitness": dev.bitness,
                        "bridged_32bit": bool(dev.bitness == 32 and proc_bits == 64),
                    },
                )
            )
        return out

    def open(self, config: TransportConfig) -> J2534Connection:
        proto = _resolve_j2534_protocol(config.interface, config.protocol)
        is_kline = proto in ("iso9141", "kline", "iso14230", "kwp2000")
        raw_baud = int(config.bitrate or 0)
        if is_kline:
            baud = (
                J2534_KLINE_DEFAULT_BAUDRATE
                if raw_baud <= 0 or raw_baud == DEFAULT_BITRATE
                else raw_baud
            )
        else:
            baud = raw_baud if raw_baud > 0 else DEFAULT_BITRATE
        normalized = TransportConfig(
            provider_id=self.provider_id,
            interface=proto,
            channel=config.channel.strip(),
            bitrate=baud,
            listen_only=bool(config.listen_only),
            reset_channel=False,
            protocol=proto,
            options=dict(config.options),
        )
        conn = J2534Connection(normalized, dll_loader=self._dll_loader)
        conn.open()
        return conn


__all__ = [
    "J2534_BLOCK_FILTER",
    "J2534_BRIDGE_EXE_NAME",
    "J2534_CAN_29BIT_ID",
    "J2534_CFG_DATA_RATE",
    "J2534_CFG_LOOPBACK",
    "J2534_CFG_P1_MAX",
    "J2534_CFG_P3_MIN",
    "J2534_CFG_P4_MIN",
    "J2534_ERROR_NAMES",
    "J2534_ERR_BUFFER_EMPTY",
    "J2534_ERR_BUFFER_FULL",
    "J2534_ERR_BUFFER_OVERFLOW",
    "J2534_ERR_CHANNEL_IN_USE",
    "J2534_ERR_DEVICE_IN_USE",
    "J2534_ERR_DEVICE_NOT_CONNECTED",
    "J2534_ERR_EXCEEDED_LIMIT",
    "J2534_ERR_FAILED",
    "J2534_ERR_INVALID_CHANNEL_ID",
    "J2534_ERR_INVALID_FILTER_ID",
    "J2534_ERR_INVALID_FLAGS",
    "J2534_ERR_INVALID_IOCTL_ID",
    "J2534_ERR_INVALID_IOCTL_VALUE",
    "J2534_ERR_INVALID_MSG",
    "J2534_ERR_INVALID_MSG_ID",
    "J2534_ERR_INVALID_PROTOCOL_ID",
    "J2534_ERR_INVALID_TIME_INTERVAL",
    "J2534_ERR_MSG_PROTOCOL_ID",
    "J2534_ERR_NOT_SUPPORTED",
    "J2534_ERR_NO_FLOW_CONTROL",
    "J2534_ERR_NULL_PARAMETER",
    "J2534_ERR_PIN_INVALID",
    "J2534_ERR_TIMEOUT",
    "J2534_FLOW_CONTROL_FILTER",
    "J2534_IOCTL_CLEAR_FUNCT_MSG_LOOKUP_TABLE",
    "J2534_IOCTL_CLEAR_MSG_FILTERS",
    "J2534_IOCTL_CLEAR_PERIODIC_MSGS",
    "J2534_IOCTL_CLEAR_RX_BUFFER",
    "J2534_IOCTL_CLEAR_TX_BUFFER",
    "J2534_IOCTL_FAST_INIT",
    "J2534_IOCTL_FIVE_BAUD_INIT",
    "J2534_IOCTL_GET_CONFIG",
    "J2534_IOCTL_READ_PROG_VOLTAGE",
    "J2534_IOCTL_READ_VBATT",
    "J2534_IOCTL_SET_CONFIG",
    "J2534_ISO9141_NO_CHECKSUM",
    "J2534_ISO15765_ADDR_TYPE",
    "J2534_ISO15765_FRAME_PAD",
    "J2534_KLINE_DEFAULT_BAUDRATE",
    "J2534_PASS_FILTER",
    "J2534_PROTOCOL_CAN",
    "J2534_PROTOCOL_ISO9141",
    "J2534_PROTOCOL_ISO14230",
    "J2534_PROTOCOL_ISO15765",
    "J2534_PROTOCOL_J1850PWM",
    "J2534_PROTOCOL_J1850VPW",
    "J2534_PROTOCOL_NAMES",
    "J2534_RX_IGNORE_MASK",
    "J2534_START_OF_MESSAGE",
    "J2534_STATUS_NOERROR",
    "J2534_TX_INDICATION",
    "J2534_TX_MSG_TYPE",
    "PASSTHRU_MSG",
    "PASSTHRU_REGISTRY_ROOTS",
    "SBYTE_ARRAY",
    "SCONFIG",
    "SCONFIG_LIST",
    "J2534Connection",
    "J2534DeviceInfo",
    "J2534Error",
    "J2534Transport",
    "_CtypesJ2534Api",
    "_SubprocessJ2534Api",
    "_default_j2534_api_loader",
    "discover_j2534_devices",
    "find_j2534_bridge_x86",
    "read_pe_bitness",
]
