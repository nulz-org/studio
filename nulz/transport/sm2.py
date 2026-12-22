"""Native user-space Scanmatik 2 / 2 Pro (``nulz-sm2``) TransportProvider.

Supports cross-platform ``libusb`` raw CAN / CAN-FD, hardware ISO-TP Flow Control
offload (``j2534_hw_fc``), K-Line (``ISO9141`` / ``ISO14230`` with 5-baud and fast
init), OBD pin multiplexing, internal 120-ohm CAN termination on pins 6/14,
non-intrusive OBD pin-16 ``VBATT`` readout, and fail-closed programming voltage
control.

Imports ``nulz_sm2`` lazily so minimal Qt-only or headless environments without
USB libraries can still import ``nulz.transport``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from nulz.model import DEFAULT_BITRATE
from nulz.transport.base import (
    DiscoveredDevice,
    TransportCapabilities,
    TransportConfig,
    TransportOptionSpec,
    TransportProvider,
)
from nulz.transport.sm2_connection import Sm2Connection
from nulz.transport.sm2_defs import (
    _KLINE_PROTOCOLS,
    SM2_CAN_PIN_PAIR_CHOICES,
    SM2_DEFAULT_KLINE_BAUDRATE,
    SM2_KLINE_PIN_CHOICES,
    SM2_USB_PID,
    SM2_USB_VID,
    _load_sm2,
    _resolve_sm2_protocol,
    format_sm2_channel_label,
    parse_sm2_can_pins,
    parse_sm2_channel,
    parse_sm2_kline_pins,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

logger = logging.getLogger("nulz.transport.sm2")

_SUPPORTED_INTERFACES: tuple[str, ...] = ("can", "iso15765", "iso9141", "iso14230")


class Sm2Transport(TransportProvider):
    """Native Scanmatik 2 / 2 Pro USB TransportProvider over ``nulz-sm2``."""

    provider_id: str = "sm2"
    display_name: str = "Scanmatik 2 / 2 Pro (Native USB)"
    kind = "can"
    capabilities = TransportCapabilities(
        can_frames=True,
        raw_tx=True,
        listen_only=True,
        isotp_native=True,
        kline_bytes=True,
    )

    def __init__(
        self,
        *,
        discover_fn: Callable[[], Sequence[Any]] | None = None,
        device_factory: Callable[[dict[str, Any]], Any] | None = None,
    ) -> None:
        self._discover_fn = discover_fn
        self._device_factory = device_factory

    def supported_interfaces(self) -> tuple[str, ...]:
        return _SUPPORTED_INTERFACES

    def live_can_interfaces(self) -> tuple[str, ...]:
        return ("can",)

    def supports_hardware_listen_only(self, interface: str | None = None) -> bool:
        iface = (interface or "can").strip().lower()
        return iface in ("", "can", "sm2")

    def default_config(self) -> TransportConfig:
        return TransportConfig(
            provider_id=self.provider_id,
            interface="can",
            channel="0",
            bitrate=DEFAULT_BITRATE,
            listen_only=False,
            protocol="can",
        )

    def option_specs(self) -> tuple[TransportOptionSpec, ...]:
        return (
            TransportOptionSpec(
                key="can_pins",
                label="OBD CAN pin pair",
                option_type="choice",
                default="6/14",
                choices=SM2_CAN_PIN_PAIR_CHOICES,
                description="OBD-II CAN-H / CAN-L pin multiplexer pair (session-only)",
            ),
            TransportOptionSpec(
                key="termination_120_ohm",
                label="Enable 120-ohm termination (pins 6/14)",
                option_type="bool",
                default=False,
                description="Enable internal 120-ohm CAN termination resistor on pins 6/14",
            ),
            TransportOptionSpec(
                key="kline_pins",
                label="K-Line OBD pins",
                option_type="choice",
                default="7/15",
                choices=SM2_KLINE_PIN_CHOICES,
                description="OBD-II K-Line / L-Line pins for ISO9141 / ISO14230 (session-only)",
            ),
        )

    def is_available(self) -> tuple[bool, str]:
        if self._device_factory is not None or self._discover_fn is not None:
            return True, "Scanmatik 2 / 2 Pro (custom backend)"
        sm2 = _load_sm2()
        if sm2 is None:
            return False, "nulz-sm2 is not installed"
        try:
            sm2.resolve_libusb_backend()
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)
        return True, "Scanmatik 2 / 2 Pro (native libusb)"

    def discover(self) -> list[DiscoveredDevice]:
        """Passively enumerate connected SM2 / SM2 Pro USB adapters without claiming them."""
        if self._discover_fn is not None:
            raw_devices = list(self._discover_fn())
        else:
            sm2 = _load_sm2()
            if sm2 is None:
                return []
            try:
                raw_devices = list(sm2.find_sm2_usb_devices())
            except Exception:
                logger.debug("SM2 USB discovery failed", exc_info=True)
                return []

        found: list[DiscoveredDevice] = []
        for idx, dev in enumerate(raw_devices):
            bus_val = getattr(dev, "bus", None)
            addr_val = getattr(dev, "address", None)
            if bus_val is not None and addr_val is not None:
                channel = f"{int(bus_val)}:{int(addr_val)}"
            else:
                channel = str(idx)
            label = f"sm2: {format_sm2_channel_label(channel)}"
            vid = int(getattr(dev, "idVendor", SM2_USB_VID) or SM2_USB_VID)
            pid = int(getattr(dev, "idProduct", SM2_USB_PID) or SM2_USB_PID)
            found.append(
                DiscoveredDevice(
                    provider_id=self.provider_id,
                    interface="can",
                    channel=channel,
                    label=label,
                    protocol_hint="can",
                    details={
                        "index": idx,
                        "bus": int(bus_val) if bus_val is not None else None,
                        "address": int(addr_val) if addr_val is not None else None,
                        "vid": vid,
                        "pid": pid,
                    },
                )
            )
        return found

    def open(self, config: TransportConfig) -> Sm2Connection:
        proto = _resolve_sm2_protocol(config.interface, config.protocol)
        is_kline = proto in _KLINE_PROTOCOLS
        raw_baud = int(config.bitrate or 0)
        if is_kline:
            baud = (
                SM2_DEFAULT_KLINE_BAUDRATE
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
        conn = Sm2Connection(normalized, device_factory=self._device_factory)
        conn.open()
        return conn


__all__ = [
    "SM2_CAN_PIN_PAIR_CHOICES",
    "SM2_DEFAULT_KLINE_BAUDRATE",
    "SM2_KLINE_PIN_CHOICES",
    "SM2_USB_PID",
    "SM2_USB_VID",
    "Sm2Connection",
    "Sm2Transport",
    "format_sm2_channel_label",
    "parse_sm2_can_pins",
    "parse_sm2_channel",
    "parse_sm2_kline_pins",
]
