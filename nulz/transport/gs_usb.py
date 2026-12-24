"""Native user-space ``gs_usb`` / ``candleLight`` (``nulz-gsusb``) TransportProvider.

Supports cross-platform ``pyusb``/``libusb`` raw CAN with opt-in adaptive Bulk IN
frame batching (``GS_CAN_FEATURE_BATCH_RX``) and automatic hardware ISO-TP
(``GS_USB_BREQ_ISOTP_INFO`` / ``0x50..0x52``) on patched ``candleLight`` firmware
with transparent software ISO-TP fallback on stock adapters.

Re-exports low-level ``nulz_gsusb`` bindings from ``nulz.transport.gs_usb_defs``
and ``GsUsbConnection`` from ``nulz.transport.gs_usb_connection``.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

from nulz.model import DEFAULT_BITRATE
from nulz.transport.base import (
    DiscoveredDevice,
    TransportCapabilities,
    TransportConfig,
    TransportOptionSpec,
    TransportProvider,
)
from nulz.transport.gs_usb_connection import GsUsbConnection
from nulz.transport.gs_usb_defs import (
    CAN_EFF_FLAG,
    CAN_EFF_MASK,
    CAN_ERR_FLAG,
    CAN_RTR_FLAG,
    CAN_SFF_MASK,
    GS_CAN_FEATURE_BATCH_RX,
    GS_CAN_FEATURE_LISTEN_ONLY,
    GS_CAN_FEATURE_PAD_PKTS_TO_MAX_PKT_SIZE,
    GS_CAN_MODE_HW_TIMESTAMP,
    GS_CAN_MODE_LISTEN_ONLY,
    GS_CAN_MODE_LOOP_BACK,
    GS_CAN_MODE_NORMAL,
    GS_CAN_MODE_RESET,
    GS_CAN_MODE_START,
    GS_ISOTP_FEAT_NRC78,
    GS_USB_BATCH_RX_READ_SIZE,
    GS_USB_BREQ_BITTIMING,
    GS_USB_BREQ_BT_CONST,
    GS_USB_BREQ_HOST_FORMAT,
    GS_USB_BREQ_MODE,
    GS_USB_ENDPOINT_IN,
    GS_USB_ENDPOINT_OUT,
    GS_USB_NONE_ECHO_ID,
    GS_USB_VID_PIDS,
    CandleLightIsoTpInfo,
    CandleLightIsoTpTransport,
    GsUsbCapability,
    GsUsbFrame,
    NativeGsUsbBus,
    UsbControlTransferHungError,
    candidate_gs_usb_devices,
    compute_gs_usb_bittiming,
    ctrl_transfer_bounded,
    ensure_pyusb_libusb_backend,
    find_gs_usb_devices,
    has_nulz_gsusb,
    probe_gs_usb_hardware_isotp,
    read_usb_product_safe,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence


def format_gs_usb_label(product: str, channel: str) -> str:
    """Format a human-readable ``gs_usb`` display name while keeping ``bus:addr`` visible."""
    ch = str(channel or "").strip()
    prod = str(product or "").strip()
    if not prod:
        return ch
    if not ch or ch in prod:
        return prod
    return f"{prod} ({ch})"


def _dispose_usb_device(dev: Any) -> None:  # noqa: ANN401
    with contextlib.suppress(Exception):
        import usb.util  # noqa: PLC0415

        usb.util.dispose_resources(dev)


def resolve_gs_usb_channel_display_name(channel: str) -> str:
    """Resolve a friendly display label for a ``gs_usb`` channel (e.g. ``canable (128:5)``)."""
    ch = str(channel or "").strip()
    if not ch:
        return ch
    with contextlib.suppress(Exception):
        ensure_pyusb_libusb_backend()
        for idx, dev in enumerate(find_gs_usb_devices()):
            hung = False
            try:
                bus_val = getattr(dev, "bus", None)
                addr_val = getattr(dev, "address", None)
                dev_ch = (
                    f"{int(bus_val)}:{int(addr_val)}"
                    if bus_val is not None and addr_val is not None
                    else str(idx)
                )
                if dev_ch != ch and str(idx) != ch:
                    continue
                prod, hung = read_usb_product_safe(dev, timeout_ms=200)
                if prod:
                    return format_gs_usb_label(prod, ch)
            finally:
                if not hung:
                    _dispose_usb_device(dev)
    return ch


def _probe_gs_usb_device(idx: int, dev: Any) -> tuple[str, str, dict[str, Any]] | None:  # noqa: ANN401
    hung = False
    try:
        bus_val = getattr(dev, "bus", None)
        addr_val = getattr(dev, "address", None)
        prod, hung = read_usb_product_safe(dev, timeout_ms=200)
        if hung:
            return None
        ch = (
            f"{int(bus_val)}:{int(addr_val)}"
            if bus_val is not None and addr_val is not None
            else str(idx)
        )
        label = f"gs_usb: {format_gs_usb_label(prod, ch)}"
        details = {
            "interface": "can",
            "bus": bus_val,
            "address": addr_val,
            "index": idx,
            "product": prod,
        }
        return ch, label, details
    finally:
        if not hung:
            _dispose_usb_device(dev)


class GsUsbTransport(TransportProvider):
    """Native ``gs_usb`` / ``candleLight`` USB TransportProvider over ``nulz-gsusb``."""

    provider_id: str = "gs_usb"
    display_name: str = "gs_usb / candleLight (Native USB)"
    kind = "can"
    capabilities = TransportCapabilities(
        can_frames=True,
        raw_tx=True,
        listen_only=True,
        isotp_native=True,
    )

    def __init__(
        self,
        *,
        discover_fn: Callable[[], Sequence[Any]] | None = None,
        bus_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._discover_fn = discover_fn
        self._bus_factory = bus_factory

    def supported_interfaces(self) -> tuple[str, ...]:
        return ("can",)

    def live_can_interfaces(self) -> tuple[str, ...]:
        return ("can",)

    def supports_hardware_listen_only(self, interface: str | None = None) -> bool:
        del interface
        return True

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
                key="channel",
                label="Channel",
                option_type="text",
                default="0",
                placeholder="0 or 20:5 (USB bus:addr)",
                description="USB adapter index or bus:address identifier",
            ),
            TransportOptionSpec(
                key="bitrate",
                label="Bitrate",
                option_type="choice",
                default=DEFAULT_BITRATE,
                choices=(
                    ("500 kbit/s (Standard)", 500_000),
                    ("250 kbit/s", 250_000),
                    ("125 kbit/s", 125_000),
                    ("1000 kbit/s", 1_000_000),
                ),
                description="CAN bus bit rate",
            ),
        )

    def is_available(self) -> tuple[bool, str]:
        if self._bus_factory is not None or self._discover_fn is not None:
            return True, "gs_usb / candleLight (custom backend)"
        if not has_nulz_gsusb():
            return False, "nulz-gsusb is not installed"
        ensure_pyusb_libusb_backend()
        try:
            from usb.backend import libusb1  # noqa: PLC0415

            if libusb1.get_backend() is None:
                return False, "libusb-1.0 backend is not available"
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)
        return True, "gs_usb / candleLight (native libusb)"

    def discover(self) -> list[DiscoveredDevice]:
        """Passively enumerate connected ``gs_usb`` / ``candleLight`` USB adapters."""
        if self._discover_fn is not None:
            raw_devices = list(self._discover_fn())
        else:
            raw_devices = []
            with contextlib.suppress(Exception):
                raw_devices = list(find_gs_usb_devices())

        found: list[DiscoveredDevice] = []
        seen: set[str] = set()
        for idx, dev in enumerate(raw_devices):
            probed = _probe_gs_usb_device(idx, dev)
            if probed is None:
                continue
            ch, label, details = probed
            if ch in seen:
                continue
            seen.add(ch)
            found.append(
                DiscoveredDevice(
                    provider_id=self.provider_id,
                    interface="can",
                    channel=ch,
                    label=label,
                    protocol_hint="can",
                    details=details,
                )
            )
        return found

    def open(self, config: TransportConfig) -> GsUsbConnection:
        ch = config.channel.strip() or "0"
        normalized = TransportConfig(
            provider_id=self.provider_id,
            interface="can",
            channel=ch,
            bitrate=int(config.bitrate or DEFAULT_BITRATE),
            listen_only=bool(config.listen_only),
            reset_channel=False,
            protocol="can",
            options=dict(config.options),
        )
        conn = GsUsbConnection(normalized, bus_factory=self._bus_factory)
        conn.open()
        return conn


__all__ = [
    "CAN_EFF_FLAG",
    "CAN_EFF_MASK",
    "CAN_ERR_FLAG",
    "CAN_RTR_FLAG",
    "CAN_SFF_MASK",
    "GS_CAN_FEATURE_BATCH_RX",
    "GS_CAN_FEATURE_LISTEN_ONLY",
    "GS_CAN_FEATURE_PAD_PKTS_TO_MAX_PKT_SIZE",
    "GS_CAN_MODE_HW_TIMESTAMP",
    "GS_CAN_MODE_LISTEN_ONLY",
    "GS_CAN_MODE_LOOP_BACK",
    "GS_CAN_MODE_NORMAL",
    "GS_CAN_MODE_RESET",
    "GS_CAN_MODE_START",
    "GS_ISOTP_FEAT_NRC78",
    "GS_USB_BATCH_RX_READ_SIZE",
    "GS_USB_BREQ_BITTIMING",
    "GS_USB_BREQ_BT_CONST",
    "GS_USB_BREQ_HOST_FORMAT",
    "GS_USB_BREQ_MODE",
    "GS_USB_ENDPOINT_IN",
    "GS_USB_ENDPOINT_OUT",
    "GS_USB_NONE_ECHO_ID",
    "GS_USB_VID_PIDS",
    "CandleLightIsoTpInfo",
    "CandleLightIsoTpTransport",
    "GsUsbCapability",
    "GsUsbConnection",
    "GsUsbFrame",
    "GsUsbTransport",
    "NativeGsUsbBus",
    "UsbControlTransferHungError",
    "candidate_gs_usb_devices",
    "compute_gs_usb_bittiming",
    "ctrl_transfer_bounded",
    "ensure_pyusb_libusb_backend",
    "find_gs_usb_devices",
    "format_gs_usb_label",
    "has_nulz_gsusb",
    "probe_gs_usb_hardware_isotp",
    "read_usb_product_safe",
    "resolve_gs_usb_channel_display_name",
]
