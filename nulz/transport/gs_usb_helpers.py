"""Compatibility re-exports for ``nulz.transport.gs_usb`` helpers.

All ``gs_usb`` / ``candleLight`` USB handling now lives in
:mod:`nulz.transport.gs_usb` directly over ``pyusb`` without runtime
monkey-patches.
"""

from __future__ import annotations

from nulz.transport.gs_usb import (
    GS_CAN_FEATURE_BATCH_RX,
    GS_CAN_FEATURE_PAD_PKTS_TO_MAX_PKT_SIZE,
    GS_USB_BATCH_RX_READ_SIZE,
    GS_USB_BREQ_MODE,
    GS_USB_VID_PIDS,
    NativeGsUsbBus,
    ensure_pyusb_libusb_backend,
    find_gs_usb_devices,
    read_usb_product_safe,
)

__all__ = [
    "GS_CAN_FEATURE_BATCH_RX",
    "GS_CAN_FEATURE_PAD_PKTS_TO_MAX_PKT_SIZE",
    "GS_USB_BATCH_RX_READ_SIZE",
    "GS_USB_BREQ_MODE",
    "GS_USB_VID_PIDS",
    "NativeGsUsbBus",
    "ensure_pyusb_libusb_backend",
    "find_gs_usb_devices",
    "read_usb_product_safe",
]
