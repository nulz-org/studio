"""Generic USB / ``gs_usb`` / ``candleLight`` runtime helpers for ``python-can``.

These helpers wire bundled ``libusb_package`` into ``pyusb``, discover standard
``gs_usb`` / ``candleLight`` USB adapters, avoid destructive USB device resets
on macOS, and guard against sub-millisecond timeout rounding in ``python-can``.
"""

from __future__ import annotations

from collections import deque
import sys
import threading
from typing import Any

_MACOS_PATCH_LOCK = threading.Lock()
_LIBUSB_PATCH_LOCK = threading.Lock()
_RECV_TIMEOUT_PATCH_LOCK = threading.Lock()
_BATCH_RX_PATCH_LOCK = threading.Lock()

# Standard gs_usb / candleLight USB VID:PID pairs (same set as python-can gs_usb).
GS_USB_VID_PIDS: tuple[tuple[int, int], ...] = (
    (0x1D50, 0x606F),  # candleLight / CANable / Geschwister Schneider
    (0x1209, 0x2323),  # InterBiometrics / CES CANext
    (0x1CD2, 0x606F),  # CANalyst-II / candleLight clones
    (0x16D0, 0x10B8),  # BudgetCAN / candleLight clones
)

GS_USB_BREQ_MODE = 0x02
GS_CAN_FEATURE_PAD_PKTS_TO_MAX_PKT_SIZE = 1 << 7
GS_CAN_FEATURE_BATCH_RX = 1 << 24
GS_USB_BATCH_RX_READ_SIZE = 512


def ensure_pyusb_libusb_backend() -> bool:
    """Wire bundled ``libusb_package`` into ``pyusb``'s ``libusb1`` backend when installed."""
    with _LIBUSB_PATCH_LOCK:
        try:
            import libusb_package
            import usb.backend.libusb1 as libusb1
        except Exception:
            return False

        if getattr(libusb1.get_backend, "_nulz_libusb_package_patched", False):
            return True

        orig_get_backend = libusb1.get_backend

        def _wrapped_get_backend(find_library: Any = None) -> Any:
            if find_library is None:
                try:
                    backend = orig_get_backend(find_library=libusb_package.find_library)
                except Exception:
                    backend = None
                if backend is not None:
                    return backend
            return orig_get_backend(find_library=find_library)

        _wrapped_get_backend._nulz_libusb_package_patched = True  # type: ignore[attr-defined]
        libusb1.get_backend = _wrapped_get_backend  # type: ignore[assignment]
        return True


def find_gs_usb_devices(
    *,
    bus: int | None = None,
    address: int | None = None,
) -> list[Any]:
    """Discover connected ``gs_usb`` / ``candleLight`` USB devices ordered by bus and address."""
    ensure_pyusb_libusb_backend()
    import usb.core

    found: list[Any] = []
    seen_bus_addr: set[tuple[int, int]] = set()
    for vid, pid in GS_USB_VID_PIDS:
        kwargs: dict[str, Any] = {"find_all": True, "idVendor": vid, "idProduct": pid}
        if bus is not None:
            kwargs["bus"] = int(bus)
        if address is not None:
            kwargs["address"] = int(address)
        devs = usb.core.find(**kwargs)
        if devs is not None:
            for dev in devs:
                d_bus = getattr(dev, "bus", None)
                d_addr = getattr(dev, "address", None)
                if d_bus is not None and d_addr is not None:
                    key = (int(d_bus), int(d_addr))
                    if key in seen_bus_addr:
                        continue
                    seen_bus_addr.add(key)
                found.append(dev)
    found.sort(key=lambda d: (int(getattr(d, "bus", 0) or 0), int(getattr(d, "address", 0) or 0)))
    return found


def patch_gs_usb_macos_start() -> bool:
    """Avoid ``libusb_reset_device()`` in ``gs_usb.GsUsb.start()`` on macOS."""
    if sys.platform != "darwin":
        return False
    with _MACOS_PATCH_LOCK:
        try:
            from gs_usb.gs_usb import (
                GS_CAN_MODE_HW_TIMESTAMP,
                GS_CAN_MODE_NORMAL,
                GS_CAN_MODE_START,
                GsUsb,
            )
            from gs_usb.gs_usb_structures import DeviceMode
        except Exception:
            return False

        if getattr(GsUsb.start, "_macos_no_usb_reset_patched", False):
            return True

        def _macos_safe_start(self: Any, flags: int = (GS_CAN_MODE_NORMAL | GS_CAN_MODE_HW_TIMESTAMP)) -> None:
            try:
                if self.gs_usb.is_kernel_driver_active(0):
                    self.gs_usb.detach_kernel_driver(0)
            except Exception:
                pass
            try:
                self.stop()
            except Exception:
                pass
            eff_flags = int(flags) & int(self.device_capability.feature)
            self.device_flags = eff_flags
            mode = DeviceMode(GS_CAN_MODE_START, eff_flags)
            self.gs_usb.ctrl_transfer(0x41, GS_USB_BREQ_MODE, 0, 0, mode.pack())

        _macos_safe_start._macos_no_usb_reset_patched = True  # type: ignore[attr-defined]
        GsUsb.start = _macos_safe_start  # type: ignore[method-assign]
        return True


def patch_gs_usb_recv_timeout() -> bool:
    """Prevent ``python-can`` ``GsUsbBus._recv_internal`` from rounding sub-ms timeouts to 0."""
    with _RECV_TIMEOUT_PATCH_LOCK:
        try:
            from can.interfaces.gs_usb import GsUsbBus
        except Exception:
            return False

        if getattr(GsUsbBus._recv_internal, "_nulz_min_1ms_timeout_patched", False):
            return True

        orig_recv_internal = GsUsbBus._recv_internal

        def _safe_recv_internal(self: Any, timeout: float | None) -> Any:
            if timeout is not None and 0.0 < timeout < 0.001:
                timeout = 0.001
            return orig_recv_internal(self, timeout)

        _safe_recv_internal._nulz_min_1ms_timeout_patched = True  # type: ignore[attr-defined]
        GsUsbBus._recv_internal = _safe_recv_internal  # type: ignore[method-assign]
        return True


def patch_gs_usb_batch_rx() -> bool:
    """Enable adaptive Bulk IN frame coalescing when advertised by ``gs_usb`` firmware.

    When firmware advertises ``GS_CAN_FEATURE_BATCH_RX`` (bit 24), requests it on
    ``GsUsb.start()`` and unpacks multi-frame Bulk IN transfers (up to 512 bytes)
    transparently inside ``GsUsb.read()``. Stock firmware without bit 24 is
    unaffected and stays on the original single-frame path.
    """
    with _BATCH_RX_PATCH_LOCK:
        try:
            import usb.core
            from gs_usb.gs_usb import (
                GS_CAN_MODE_HW_TIMESTAMP,
                GS_CAN_MODE_NORMAL,
                GS_CAN_MODE_START,
                GsUsb,
            )
            from gs_usb.gs_usb_frame import GsUsbFrame
            from gs_usb.gs_usb_structures import DeviceMode
        except Exception:
            return False

        if getattr(GsUsb.read, "_gs_usb_batch_rx_patched", False):
            return True

        orig_start = GsUsb.start
        orig_stop = GsUsb.stop
        orig_read = GsUsb.read

        def _batch_start(
            self: Any,
            flags: int = (GS_CAN_MODE_NORMAL | GS_CAN_MODE_HW_TIMESTAMP),
        ) -> None:
            q = getattr(self, "_gs_rx_batch_queue", None)
            if q is not None:
                q.clear()
            cap_feature = int(self.device_capability.feature)
            want_batch = bool(cap_feature & GS_CAN_FEATURE_BATCH_RX) and not bool(
                int(flags) & GS_CAN_FEATURE_PAD_PKTS_TO_MAX_PKT_SIZE
            )
            if getattr(orig_start, "_macos_no_usb_reset_patched", False):
                eff_in = int(flags) | GS_CAN_FEATURE_BATCH_RX if want_batch else int(flags)
                orig_start(self, eff_in)
                return
            orig_start(self, flags)
            if want_batch and not (int(getattr(self, "device_flags", 0) or 0) & GS_CAN_FEATURE_BATCH_RX):
                eff_flags = int(self.device_flags) | GS_CAN_FEATURE_BATCH_RX
                self.device_flags = eff_flags
                mode = DeviceMode(GS_CAN_MODE_START, eff_flags)
                self.gs_usb.ctrl_transfer(0x41, GS_USB_BREQ_MODE, 0, 0, mode.pack())

        def _batch_stop(self: Any) -> None:
            q = getattr(self, "_gs_rx_batch_queue", None)
            if q is not None:
                q.clear()
            orig_stop(self)

        def _batch_read(self: Any, frame: Any, timeout_ms: int) -> bool:
            flags = int(getattr(self, "device_flags", 0) or 0)
            if (flags & GS_CAN_FEATURE_BATCH_RX) == 0:
                return bool(orig_read(self, frame, timeout_ms))

            hw_timestamps = (flags & GS_CAN_MODE_HW_TIMESTAMP) == GS_CAN_MODE_HW_TIMESTAMP
            frame_size = int(frame.__sizeof__(hw_timestamps))
            q = getattr(self, "_gs_rx_batch_queue", None)
            if q is None:
                q = deque()
                self._gs_rx_batch_queue = q
            if q:
                GsUsbFrame.unpack_into(frame, q.popleft(), hw_timestamps)
                return True

            try:
                raw = self.gs_usb.read(0x81, GS_USB_BATCH_RX_READ_SIZE, timeout_ms)
            except usb.core.USBError:
                return False
            data = raw if isinstance(raw, (bytes, bytearray)) else bytes(raw)
            n_bytes = len(data)
            if n_bytes < frame_size:
                return False
            GsUsbFrame.unpack_into(frame, data[:frame_size], hw_timestamps)
            for off in range(frame_size, n_bytes - frame_size + 1, frame_size):
                q.append(data[off : off + frame_size])
            return True

        _batch_start._gs_usb_batch_rx_patched = True  # type: ignore[attr-defined]
        if getattr(orig_start, "_macos_no_usb_reset_patched", False):
            _batch_start._macos_no_usb_reset_patched = True  # type: ignore[attr-defined]
        _batch_stop._gs_usb_batch_rx_patched = True  # type: ignore[attr-defined]
        _batch_read._gs_usb_batch_rx_patched = True  # type: ignore[attr-defined]
        GsUsb.start = _batch_start  # type: ignore[method-assign]
        GsUsb.stop = _batch_stop  # type: ignore[method-assign]
        GsUsb.read = _batch_read  # type: ignore[method-assign]
        return True


__all__ = [
    "GS_CAN_FEATURE_BATCH_RX",
    "GS_CAN_FEATURE_PAD_PKTS_TO_MAX_PKT_SIZE",
    "GS_USB_BATCH_RX_READ_SIZE",
    "GS_USB_BREQ_MODE",
    "GS_USB_VID_PIDS",
    "ensure_pyusb_libusb_backend",
    "find_gs_usb_devices",
    "patch_gs_usb_batch_rx",
    "patch_gs_usb_macos_start",
    "patch_gs_usb_recv_timeout",
]
