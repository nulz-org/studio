"""Native ``pyusb`` driver for ``gs_usb`` / ``candleLight`` USB-CAN adapters.

Communicates directly with ``gs_usb`` USB devices (VID:PID ``1D50:606F`` and
standard clones) over ``pyusb`` / ``libusb1``, without importing ``gs-usb`` or
``can.interfaces.gs_usb`` and without runtime monkey-patches.

Key properties:
- Clean CAN channel reset via ``GS_USB_BREQ_MODE(RESET)`` (never calls
  ``libusb_reset_device()``, which breaks macOS VirtualHere / ``AppleUSBUserHCI``).
- Exact CiA / bxCAN bit timing derived from ``GS_USB_BREQ_BT_CONST`` ``fclk_can``.
- Opt-in adaptive Bulk IN frame batching (``GS_CAN_FEATURE_BATCH_RX``, bit 24)
  with transparent single-frame fallback on stock firmware.
- OS-independent EP0 hard-timeout watchdog on macOS to survive unresponsive
  handles or stale ``AppleUSBUserHCI`` virtual ports.
- Automatic ``SET_INTERFACE(0, 0)`` recovery after idle ``EP1 IN`` timeouts on
  macOS so ``AppleUSBUserHCI`` does not wedge subsequent Bulk IN reads.
- Explicit public ``usb_dev`` and ``clear_rx_queue()`` hooks for hardware ISO-TP
  plugins without poking into private driver internals.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import logging
import struct
import sys
import threading
import time
from typing import Any, Callable

from nulz.transport.base import TransportError

logger = logging.getLogger("nulz.transport.gs_usb")

_LIBUSB_PATCH_LOCK = threading.Lock()

# Standard gs_usb / candleLight USB VID:PID pairs.
GS_USB_VID_PIDS: tuple[tuple[int, int], ...] = (
    (0x1D50, 0x606F),  # candleLight / CANable / Geschwister Schneider
    (0x1209, 0x2323),  # InterBiometrics / CES CANext
    (0x1CD2, 0x606F),  # CANalyst-II / candleLight clones
    (0x16D0, 0x10B8),  # BudgetCAN / candleLight clones
)

GS_USB_ENDPOINT_IN = 0x81
GS_USB_ENDPOINT_OUT = 0x02

USB_REQ_VENDOR_IFACE_OUT = 0x41  # DIR_OUT | TYPE_VENDOR | RECIP_INTERFACE
USB_REQ_VENDOR_IFACE_IN = 0xC1   # DIR_IN  | TYPE_VENDOR | RECIP_INTERFACE

GS_USB_BREQ_HOST_FORMAT = 0x00
GS_USB_BREQ_BITTIMING = 0x01
GS_USB_BREQ_MODE = 0x02
GS_USB_BREQ_BT_CONST = 0x04

GS_CAN_MODE_RESET = 0
GS_CAN_MODE_START = 1

GS_CAN_MODE_NORMAL = 0
GS_CAN_MODE_LOOP_BACK = 1 << 1
GS_CAN_MODE_HW_TIMESTAMP = 1 << 4
GS_CAN_FEATURE_PAD_PKTS_TO_MAX_PKT_SIZE = 1 << 7
GS_CAN_FEATURE_BATCH_RX = 1 << 24

GS_USB_NONE_ECHO_ID = 0xFFFFFFFF
GS_USB_BATCH_RX_READ_SIZE = 512

CAN_EFF_FLAG = 0x80000000
CAN_RTR_FLAG = 0x40000000
CAN_ERR_FLAG = 0x20000000
CAN_EFF_MASK = 0x1FFFFFFF
CAN_SFF_MASK = 0x000007FF

_HOST_FORMAT_STRUCT = struct.Struct("<I")
_BITTIMING_STRUCT = struct.Struct("<5I")
_MODE_STRUCT = struct.Struct("<II")
_BT_CONST_STRUCT = struct.Struct("<10I")
_FRAME_NO_TS_STRUCT = struct.Struct("<IIBBBB8s")
_FRAME_TS_STRUCT = struct.Struct("<IIBBBB8sI")


class UsbControlTransferHungError(TimeoutError):
    """Raised when a macOS USB EP0 control transfer ignores its timeout and blocks."""


@dataclass(frozen=True)
class GsUsbCapability:
    """Bit-timing constraints and feature flags from ``GS_USB_BREQ_BT_CONST``."""

    feature: int
    fclk_can: int
    tseg1_min: int
    tseg1_max: int
    tseg2_min: int
    tseg2_max: int
    sjw_max: int
    brp_min: int
    brp_max: int
    brp_inc: int


@dataclass(frozen=True)
class GsUsbFrame:
    """Decoded classic CAN frame matching ``python-can`` ``Message`` attributes."""

    arbitration_id: int
    data: bytes
    timestamp: float = 0.0
    is_extended_id: bool = False
    is_remote_frame: bool = False
    is_error_frame: bool = False
    dlc: int = 0
    is_rx: bool = True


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


def _format_usb_dev_addr(dev: Any) -> str:
    bus = getattr(dev, "bus", None)
    addr = getattr(dev, "address", None)
    if bus is not None and addr is not None:
        return f"{int(bus)}:{int(addr)}"
    return "unknown"


def _is_usb_timeout_exc(exc: Exception) -> bool:
    if isinstance(exc, (TypeError, ValueError, AttributeError, KeyError)):
        return False
    if isinstance(exc, TimeoutError):
        return True
    errno = getattr(exc, "errno", None)
    if errno in (60, 110):  # ETIMEDOUT on macOS (60) and Linux (110)
        return True
    if getattr(exc, "backend_error_code", None) == -7:  # LIBUSB_ERROR_TIMEOUT
        return True
    return "timed out" in str(exc).lower()


def _is_usb_disconnect_exc(exc: Exception) -> bool:
    errno = getattr(exc, "errno", None)
    if errno in (6, 19):  # ENXIO / ENODEV
        return True
    if getattr(exc, "backend_error_code", None) == -4:  # LIBUSB_ERROR_NO_DEVICE
        return True
    text = str(exc).lower()
    return "no such device" in text or "disconnected" in text


def _is_usb_busy_exc(exc: Exception) -> bool:
    errno = getattr(exc, "errno", None)
    if errno == 16:  # EBUSY
        return True
    if getattr(exc, "backend_error_code", None) == -6:  # LIBUSB_ERROR_BUSY
        return True
    text = str(exc).lower()
    return "resource busy" in text or "busy" in text


def _run_with_hard_timeout(
    fn: Callable[[], Any],
    *,
    hard_timeout_s: float,
    desc: str,
) -> Any:
    done = threading.Event()
    result_box: list[Any] = []
    exc_box: list[BaseException] = []

    def _worker() -> None:
        try:
            result_box.append(fn())
        except BaseException as exc:  # noqa: BLE001
            exc_box.append(exc)
        finally:
            done.set()

    worker = threading.Thread(target=_worker, name="nulz-usb-ep0-watchdog", daemon=True)
    worker.start()
    if not done.wait(max(0.05, float(hard_timeout_s))):
        raise UsbControlTransferHungError(
            f"{desc} did not complete within {hard_timeout_s:.1f}s "
            "(unresponsive macOS USB handle or stale virtual port; reconnect the adapter or restart the USB bridge)"
        )
    if exc_box:
        raise exc_box[0]
    return result_box[0]


def ctrl_transfer_bounded(
    usb_dev: Any,
    bm_request_type: int,
    b_request: int,
    w_value: int,
    w_index: int,
    data_or_wlength: Any,
    *,
    timeout_ms: int = 500,
    hard_timeout_s: float | None = None,
) -> Any:
    """Invoke ``ctrl_transfer`` with an OS-independent watchdog on macOS."""
    eff_timeout_ms = int(timeout_ms)
    if hard_timeout_s is None and sys.platform != "darwin":
        return usb_dev.ctrl_transfer(
            bm_request_type,
            b_request,
            w_value,
            w_index,
            data_or_wlength,
            timeout=eff_timeout_ms,
        )
    eff_hard_s = (
        float(hard_timeout_s)
        if hard_timeout_s is not None
        else max(1.5, (eff_timeout_ms / 1000.0) + 1.0)
    )
    return _run_with_hard_timeout(
        lambda: usb_dev.ctrl_transfer(
            bm_request_type,
            b_request,
            w_value,
            w_index,
            data_or_wlength,
            timeout=eff_timeout_ms,
        ),
        hard_timeout_s=eff_hard_s,
        desc=(
            f"USB EP0 ctrl_transfer(0x{bm_request_type:02X}/0x{b_request:02X}) "
            f"on {_format_usb_dev_addr(usb_dev)}"
        ),
    )


def read_usb_product_safe(
    dev: Any,
    *,
    timeout_ms: int = 200,
    hard_timeout_s: float | None = None,
) -> tuple[str, bool]:
    """Read ``dev.product`` safely with bounded timeout; returns ``(product, hung)``."""
    prev_timeout = getattr(dev, "default_timeout", None)

    def _read() -> str:
        try:
            if prev_timeout is not None:
                dev.default_timeout = min(int(prev_timeout), int(timeout_ms))
            return str(getattr(dev, "product", "") or "").strip()
        finally:
            if prev_timeout is not None:
                try:
                    dev.default_timeout = prev_timeout
                except Exception:
                    pass

    if hard_timeout_s is None and sys.platform != "darwin":
        try:
            return _read(), False
        except Exception:
            return "", False

    eff_hard = float(hard_timeout_s) if hard_timeout_s is not None else max(0.6, (timeout_ms / 1000.0) + 0.4)
    try:
        return str(_run_with_hard_timeout(_read, hard_timeout_s=eff_hard, desc=f"USB product read on {_format_usb_dev_addr(dev)}")), False
    except UsbControlTransferHungError as exc:
        logger.warning("%s", exc)
        return "", True
    except Exception:
        return "", False


def find_gs_usb_devices(
    *,
    bus: int | None = None,
    address: int | None = None,
) -> list[Any]:
    """Discover connected ``gs_usb`` / ``candleLight`` USB devices ordered by ``(bus, address)``."""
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


def candidate_gs_usb_devices(
    channel: str | int = "0",
    *,
    bus: int | None = None,
    address: int | None = None,
    find_fn: Callable[..., list[Any]] | None = None,
) -> tuple[list[Any], int]:
    """Resolve ``channel`` (index, ``bus:address``, or serial) into ``(devices, target_live_index)``."""
    eff_bus = bus
    eff_addr = address
    idx: int | None = None
    serial_query: str | None = None
    if eff_bus is None and eff_addr is None:
        if isinstance(channel, int):
            if channel < 0:
                raise TransportError(f"invalid negative gs_usb channel {channel!r}")
            idx = channel
        else:
            cleaned = str(channel).strip()
            if not cleaned:
                idx = 0
            elif ":" in cleaned:
                left, right = cleaned.split(":", 1)
                try:
                    eff_bus = int(left.strip(), 0)
                    eff_addr = int(right.strip(), 0)
                except ValueError as exc:
                    raise TransportError(f"invalid gs_usb bus:address channel {channel!r}") from exc
            else:
                try:
                    idx = int(cleaned, 0)
                    if idx < 0:
                        raise TransportError(f"invalid negative gs_usb channel {channel!r}")
                except ValueError:
                    serial_query = cleaned

    finder = find_fn or find_gs_usb_devices
    devs = finder(bus=eff_bus, address=eff_addr)
    if serial_query is not None:
        matched: list[Any] = []
        for dev in devs:
            try:
                sn = getattr(dev, "serial_number", None)
            except Exception:
                sn = None
            if sn is not None and str(sn).strip() == serial_query:
                matched.append(dev)
        if not matched:
            raise TransportError(f"invalid gs_usb channel or unknown USB serial {channel!r}")
        return matched, 0
    if eff_bus is not None or eff_addr is not None:
        return devs, 0
    return devs, max(0, int(idx or 0))


def compute_gs_usb_bittiming(
    fclk_can: int,
    bitrate: int,
    *,
    tseg1_min: int = 1,
    tseg1_max: int = 16,
    tseg2_min: int = 1,
    tseg2_max: int = 8,
    sjw_max: int = 4,
    brp_min: int = 1,
    brp_max: int = 1024,
    brp_inc: int = 1,
    target_sample_point: float = 0.875,
) -> tuple[int, int, int, int, int]:
    """Compute ``(prop_seg, phase_seg1, phase_seg2, sjw, brp)`` matching CiA / bxCAN constraints."""
    if fclk_can <= 0 or bitrate <= 0:
        raise ValueError(f"invalid fclk_can={fclk_can} or bitrate={bitrate}")
    eff_brp_min = max(1, int(brp_min))
    eff_sjw_max = max(1, int(sjw_max))
    best: tuple[float, float, int, int, int, int, int] | None = None
    step = max(1, int(brp_inc))
    for tq in range(1 + tseg1_max + tseg2_max, 1 + tseg1_min + tseg2_min - 1, -1):
        denom = bitrate * tq
        brp_raw = round(fclk_can / denom)
        if step > 1:
            brp = eff_brp_min + round((brp_raw - eff_brp_min) / step) * step
        else:
            brp = brp_raw
        if brp < eff_brp_min or brp > brp_max or ((brp - eff_brp_min) % step) != 0:
            continue
        actual_bitrate = fclk_can / (brp * tq)
        rate_err = abs(actual_bitrate - bitrate) / bitrate
        if rate_err > 0.005:
            continue
        tseg1 = round(tq * target_sample_point) - 1
        tseg1 = max(tseg1_min, min(tseg1_max, tseg1))
        tseg2 = tq - 1 - tseg1
        if tseg2 < tseg2_min or tseg2 > tseg2_max:
            tseg2 = max(tseg2_min, min(tseg2_max, tseg2))
            tseg1 = tq - 1 - tseg2
            if tseg1 < tseg1_min or tseg1 > tseg1_max:
                continue
        sp = (1 + tseg1) / tq
        sp_err = abs(sp - target_sample_point)
        prop_seg = 1 if tseg1 >= 2 else 0
        phase_seg1 = tseg1 - prop_seg
        sjw = max(1, min(eff_sjw_max, phase_seg1, tseg2))
        cand = (rate_err, sp_err, prop_seg, phase_seg1, tseg2, sjw, brp)
        if best is None or (cand[0], cand[1]) < (best[0], best[1]):
            best = cand
    if best is None:
        raise TransportError(
            f"cannot compute gs_usb bit timing for fclk_can={fclk_can} Hz, bitrate={bitrate} bps"
        )
    return best[2], best[3], best[4], best[5], best[6]


def _claim_usb_interface(dev: Any) -> Callable[[], None]:
    import usb.util

    detached = False
    try:
        if dev.is_kernel_driver_active(0):
            dev.detach_kernel_driver(0)
            detached = True
    except (NotImplementedError, Exception):
        pass
    try:
        try:
            active_cfg = dev.get_active_configuration()
        except Exception:
            active_cfg = None
        if active_cfg is None:
            try:
                dev.set_configuration()
            except Exception:
                pass
        usb.util.claim_interface(dev, 0)
    except Exception:
        if detached:
            try:
                dev.attach_kernel_driver(0)
            except Exception:
                pass
        try:
            usb.util.dispose_resources(dev)
        except Exception:
            pass
        raise

    def _release() -> None:
        try:
            usb.util.release_interface(dev, 0)
        except Exception:
            pass
        if detached:
            try:
                dev.attach_kernel_driver(0)
            except Exception:
                pass
        try:
            usb.util.dispose_resources(dev)
        except Exception:
            pass

    return _release


def _unpack_gs_frame(data: bytes, offset: int, *, hw_timestamps: bool) -> GsUsbFrame:
    if hw_timestamps:
        echo_id, raw_id, dlc, _ch, _flags, _res, raw_data, ts_us = _FRAME_TS_STRUCT.unpack_from(data, offset)
        ts_s = ts_us / 1_000_000.0
    else:
        echo_id, raw_id, dlc, _ch, _flags, _res, raw_data = _FRAME_NO_TS_STRUCT.unpack_from(data, offset)
        ts_s = time.time()
    is_ext = bool(raw_id & CAN_EFF_FLAG)
    is_rtr = bool(raw_id & CAN_RTR_FLAG)
    is_err = bool(raw_id & CAN_ERR_FLAG)
    arb_id = raw_id & (CAN_EFF_MASK if is_ext else CAN_SFF_MASK)
    eff_dlc = min(int(dlc), 8)
    return GsUsbFrame(
        arbitration_id=arb_id,
        data=raw_data[:eff_dlc],
        timestamp=ts_s,
        is_extended_id=is_ext,
        is_remote_frame=is_rtr,
        is_error_frame=is_err,
        dlc=eff_dlc,
        is_rx=(echo_id == GS_USB_NONE_ECHO_ID),
    )


class NativeGsUsbBus:
    """Direct ``pyusb`` CAN bus driver for ``gs_usb`` / ``candleLight`` adapters."""

    def __init__(
        self,
        *,
        channel: str | int = "0",
        bitrate: int = 500_000,
        bus: int | None = None,
        address: int | None = None,
        flags: int | None = None,
        receive_own_messages: bool = False,
        enable_batch_rx: bool = True,
        macos_ep1_recover: bool | None = None,
        device: Any = None,
        release_fn: Callable[[], None] | None = None,
        find_fn: Callable[..., list[Any]] | None = None,
        claim_fn: Callable[[Any], Callable[[], None]] | None = None,
        ep0_hard_timeout_s: float | None = None,
    ) -> None:
        self._bitrate = int(bitrate)
        self._receive_own_messages = bool(receive_own_messages)
        self._enable_batch_rx = bool(enable_batch_rx)
        self._macos_ep1_recover = (sys.platform == "darwin") if macos_ep1_recover is None else bool(macos_ep1_recover)
        self._ep0_hard_timeout_s = ep0_hard_timeout_s
        self._ctrl_lock = threading.Lock()
        self._tx_lock = threading.Lock()
        self._tx_seq = 0
        self._rx_queue: deque[GsUsbFrame] = deque()
        self._closed = False
        self._ep0_hung = False
        self.channel: int = 0

        if device is not None:
            dev = device
            rel = release_fn
            try:
                cap = self._read_bt_const(dev)
            except UsbControlTransferHungError as exc:
                self._closed = True
                self._ep0_hung = True
                raise TransportError(str(exc)) from exc
            except Exception:
                self._closed = True
                if rel is not None:
                    try:
                        rel()
                    except Exception:
                        pass
                raise
        else:
            dev, rel, cap = self._select_and_claim(
                channel=channel,
                bus=bus,
                address=address,
                find_fn=find_fn,
                claim_fn=claim_fn,
            )

        self._dev = dev
        self._release_fn = rel
        self.capability: GsUsbCapability = cap
        self.device_flags: int = 0
        self._hw_timestamps: bool = False
        self._batch_rx_enabled: bool = False
        self._frame_size: int = _FRAME_NO_TS_STRUCT.size

        try:
            self._configure_and_start(flags=flags)
        except UsbControlTransferHungError as exc:
            # Never call release_fn()/dispose_resources() while a daemon thread is
            # still blocked inside libusb_control_transfer on this handle.
            self._closed = True
            self._ep0_hung = True
            self._release_fn = None
            raise TransportError(str(exc)) from exc
        except Exception:
            self._closed = True
            if self._release_fn is not None and not self._ep0_hung:
                try:
                    self._release_fn()
                except Exception:
                    pass
                self._release_fn = None
            raise

    @property
    def usb_dev(self) -> Any:
        """Underlying ``usb.core.Device`` handle for hardware ISO-TP plugins."""
        return self._dev

    @property
    def batch_rx_enabled(self) -> bool:
        return self._batch_rx_enabled

    @property
    def hw_timestamps(self) -> bool:
        return self._hw_timestamps

    def clear_rx_queue(self) -> None:
        """Discard any buffered frames unpacked from a previous batch Bulk IN read."""
        self._rx_queue.clear()

    def _ctrl_out(
        self,
        dev: Any,
        breq: int,
        payload: bytes,
        *,
        w_value: int | None = None,
        timeout_ms: int = 500,
    ) -> None:
        val = self.channel if w_value is None else int(w_value)
        with self._ctrl_lock:
            ctrl_transfer_bounded(
                dev,
                USB_REQ_VENDOR_IFACE_OUT,
                int(breq),
                val & 0xFFFF,
                0,
                payload,
                timeout_ms=timeout_ms,
                hard_timeout_s=self._ep0_hard_timeout_s,
            )

    def _ctrl_in(
        self,
        dev: Any,
        breq: int,
        length: int,
        *,
        w_value: int | None = None,
        timeout_ms: int = 500,
    ) -> bytes:
        val = self.channel if w_value is None else int(w_value)
        with self._ctrl_lock:
            return bytes(
                ctrl_transfer_bounded(
                    dev,
                    USB_REQ_VENDOR_IFACE_IN,
                    int(breq),
                    val & 0xFFFF,
                    0,
                    int(length),
                    timeout_ms=timeout_ms,
                    hard_timeout_s=self._ep0_hard_timeout_s,
                )
            )

    def _read_bt_const(self, dev: Any) -> GsUsbCapability:
        """Read-only liveness and capability probe (never disturbs non-target adapters)."""
        bt_raw = self._ctrl_in(dev, GS_USB_BREQ_BT_CONST, _BT_CONST_STRUCT.size)
        if len(bt_raw) != _BT_CONST_STRUCT.size:
            raise TransportError(f"unexpected GS_USB_BREQ_BT_CONST length {len(bt_raw)}")
        return GsUsbCapability(*_BT_CONST_STRUCT.unpack(bt_raw))

    def _select_and_claim(
        self,
        *,
        channel: str | int,
        bus: int | None,
        address: int | None,
        find_fn: Callable[..., list[Any]] | None,
        claim_fn: Callable[[Any], Callable[[], None]] | None,
    ) -> tuple[Any, Callable[[], None], GsUsbCapability]:
        devs, target_idx = candidate_gs_usb_devices(
            channel,
            bus=bus,
            address=address,
            find_fn=find_fn,
        )
        if not devs:
            raise TransportError(f"no gs_usb/candleLight USB device found for channel {channel!r}")

        claimer = claim_fn or _claim_usb_interface
        live_seen = 0
        last_claim_err: Exception | None = None
        hung_addrs: list[str] = []

        for dev in devs:
            try:
                rel = claimer(dev)
            except Exception as exc:
                last_claim_err = exc
                if _is_usb_busy_exc(exc):
                    if live_seen == target_idx:
                        raise TransportError(
                            f"gs_usb USB device for channel {channel!r} is busy: {exc}"
                        ) from exc
                    live_seen += 1
                continue

            try:
                cap = self._read_bt_const(dev)
            except UsbControlTransferHungError as exc:
                # Do not call release()/dispose_resources() while the daemon probe thread
                # is still blocked inside libusb_control_transfer on this handle.
                logger.warning("%s", exc)
                hung_addrs.append(_format_usb_dev_addr(dev))
                continue
            except Exception as exc:
                last_claim_err = exc
                try:
                    rel()
                except Exception:
                    pass
                continue

            if live_seen != target_idx:
                try:
                    rel()
                except Exception:
                    pass
                live_seen += 1
                continue

            return dev, rel, cap

        if hung_addrs:
            joined = ", ".join(hung_addrs)
            raise TransportError(
                f"gs_usb USB device(s) at {joined} did not complete EP0 control transfer "
                "(unresponsive macOS USB handle or stale virtual port; reconnect the adapter or restart the USB bridge)"
            )
        if last_claim_err is not None:
            raise TransportError(f"failed to open gs_usb device for channel {channel!r}: {last_claim_err}") from last_claim_err
        raise TransportError(f"no active gs_usb/candleLight USB device found for channel {channel!r}")

    def _configure_and_start(self, *, flags: int | None) -> None:
        # Host byte-order marker (0x0000BEEF, wValue=1 per Linux gs_usb) and clean
        # CAN reset (never libusb_reset_device()) on the selected target device only.
        self._ctrl_out(self._dev, GS_USB_BREQ_HOST_FORMAT, _HOST_FORMAT_STRUCT.pack(0x0000BEEF), w_value=1)
        self._ctrl_out(self._dev, GS_USB_BREQ_MODE, _MODE_STRUCT.pack(GS_CAN_MODE_RESET, 0))
        cap = self.capability
        prop_seg, phase_seg1, phase_seg2, sjw, brp = compute_gs_usb_bittiming(
            cap.fclk_can,
            self._bitrate,
            tseg1_min=cap.tseg1_min,
            tseg1_max=cap.tseg1_max,
            tseg2_min=cap.tseg2_min,
            tseg2_max=cap.tseg2_max,
            sjw_max=cap.sjw_max,
            brp_min=cap.brp_min,
            brp_max=cap.brp_max,
            brp_inc=cap.brp_inc,
        )
        self._ctrl_out(
            self._dev,
            GS_USB_BREQ_BITTIMING,
            _BITTIMING_STRUCT.pack(prop_seg, phase_seg1, phase_seg2, sjw, brp),
        )

        req_flags = (GS_CAN_MODE_NORMAL | GS_CAN_MODE_HW_TIMESTAMP) if flags is None else int(flags)
        if self._enable_batch_rx and not (req_flags & GS_CAN_FEATURE_PAD_PKTS_TO_MAX_PKT_SIZE):
            req_flags |= GS_CAN_FEATURE_BATCH_RX
        eff_flags = req_flags & int(cap.feature)

        self._rx_queue.clear()
        if self._macos_ep1_recover:
            self._recover_ep1_after_timeout()
        self._ctrl_out(self._dev, GS_USB_BREQ_MODE, _MODE_STRUCT.pack(GS_CAN_MODE_START, eff_flags))
        self.device_flags = eff_flags
        self._hw_timestamps = bool(eff_flags & GS_CAN_MODE_HW_TIMESTAMP)
        self._batch_rx_enabled = bool(eff_flags & GS_CAN_FEATURE_BATCH_RX)
        self._frame_size = _FRAME_TS_STRUCT.size if self._hw_timestamps else _FRAME_NO_TS_STRUCT.size

    def _recover_ep1_after_timeout(self) -> None:
        """Reset interface 0 alternate setting on macOS startup or after idle ``EP1 IN`` timeout.

        On macOS ``AppleUSBUserHCI`` (VirtualHere), an idle Bulk IN timeout
        leaves ``pipe 1`` wedged so the next ``read(0x81, ...)`` blocks forever.
        Issuing ``SET_INTERFACE(0, 0)`` under ``_tx_lock`` resets host virtual
        pipes and STM32 endpoint data toggles without overlapping ``EP2 OUT`` TX
        and without stopping CAN or losing bit timing.
        """
        set_alt = getattr(self._dev, "set_interface_altsetting", None)
        if not callable(set_alt):
            return
        with self._tx_lock, self._ctrl_lock:
            if self._closed:
                return
            try:
                hard_s = self._ep0_hard_timeout_s if self._ep0_hard_timeout_s is not None else 2.0
                if sys.platform == "darwin" or self._ep0_hard_timeout_s is not None:
                    _run_with_hard_timeout(
                        lambda: set_alt(0, 0),
                        hard_timeout_s=hard_s,
                        desc=f"USB SET_INTERFACE(0,0) recovery on {_format_usb_dev_addr(self._dev)}",
                    )
                else:
                    set_alt(0, 0)
            except UsbControlTransferHungError as exc:
                self._ep0_hung = True
                raise TransportError(str(exc)) from exc
            except Exception as exc:
                logger.debug("gs_usb EP1 IN SET_INTERFACE(0,0) recovery failed: %s", exc)

    def send_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
        is_error_frame: bool = False,
        timeout_s: float | None = 1.0,
    ) -> None:
        """Transmit one classic CAN frame over ``EP2 OUT``."""
        if self._closed:
            raise TransportError("gs_usb bus is closed")
        raw_id = int(can_id) & (CAN_EFF_MASK if is_extended_id else CAN_SFF_MASK)
        if is_extended_id:
            raw_id |= CAN_EFF_FLAG
        if is_remote_frame:
            raw_id |= CAN_RTR_FLAG
        if is_error_frame:
            raw_id |= CAN_ERR_FLAG

        payload = bytes(data)
        dlc = min(len(payload), 8)
        padded = payload[:8].ljust(8, b"\x00")
        timeout_ms = 1000 if timeout_s is None else max(1, round(float(timeout_s) * 1000.0))

        with self._tx_lock:
            if self._closed:
                raise TransportError("gs_usb bus is closed")
            echo_id = self._tx_seq & 0x7FFFFFFF
            self._tx_seq = (self._tx_seq + 1) & 0x7FFFFFFF
            if self._hw_timestamps:
                wire = _FRAME_TS_STRUCT.pack(echo_id, raw_id, dlc, self.channel, 0, 0, padded, 0)
            else:
                wire = _FRAME_NO_TS_STRUCT.pack(echo_id, raw_id, dlc, self.channel, 0, 0, padded)
            try:
                self._dev.write(GS_USB_ENDPOINT_OUT, wire, timeout=timeout_ms)
            except Exception as exc:
                raise TransportError(f"gs_usb send failed: {exc}") from exc

    def send(self, msg: Any, timeout: float | None = None) -> None:
        """``python-can``-compatible ``send(msg, timeout=...)`` entrypoint."""
        self.send_frame(
            int(msg.arbitration_id),
            bytes(msg.data),
            is_extended_id=bool(getattr(msg, "is_extended_id", False)),
            is_remote_frame=bool(getattr(msg, "is_remote_frame", False)),
            is_error_frame=bool(getattr(msg, "is_error_frame", False)),
            timeout_s=timeout,
        )

    def _pop_next_queued(self) -> GsUsbFrame | None:
        while self._rx_queue:
            frame = self._rx_queue.popleft()
            if self._receive_own_messages or frame.is_rx:
                return frame
        return None

    def recv(self, timeout: float | None = None) -> GsUsbFrame | None:
        """Receive one classic CAN frame (unpacking batched Bulk IN transfers transparently)."""
        if self._closed:
            return None

        queued = self._pop_next_queued()
        if queued is not None:
            return queued

        if timeout is not None and float(timeout) <= 0.0:
            # Never issue a 0 ms libusb Bulk IN transfer (blocks forever in libusb)
            # or a 1 ms transfer that cancels mid-flight over USB/VirtualHere.
            return None

        deadline = None if timeout is None else (time.monotonic() + float(timeout))
        read_size = GS_USB_BATCH_RX_READ_SIZE if self._batch_rx_enabled else self._frame_size
        fsize = self._frame_size

        while not self._closed:
            if deadline is None:
                timeout_ms = 0
            else:
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    return None
                timeout_ms = max(1, round(rem * 1000.0))

            try:
                raw = self._dev.read(GS_USB_ENDPOINT_IN, read_size, timeout=timeout_ms)
            except Exception as exc:
                if self._closed:
                    return None
                if _is_usb_disconnect_exc(exc):
                    raise TransportError(f"gs_usb device disconnected: {exc}") from exc
                if _is_usb_timeout_exc(exc):
                    if self._macos_ep1_recover:
                        self._recover_ep1_after_timeout()
                    return None
                raise TransportError(f"gs_usb read failed: {exc}") from exc

            buf = raw if isinstance(raw, (bytes, bytearray)) else bytes(raw)
            n_bytes = len(buf)
            if n_bytes < fsize:
                if deadline is not None and time.monotonic() >= deadline:
                    return None
                continue

            for off in range(0, n_bytes - fsize + 1, fsize):
                self._rx_queue.append(_unpack_gs_frame(buf, off, hw_timestamps=self._hw_timestamps))

            frame = self._pop_next_queued()
            if frame is not None:
                return frame
            if deadline is not None and time.monotonic() >= deadline:
                return None

        return None

    def shutdown(self) -> None:
        """Stop the CAN channel and release the USB interface cleanly (idempotent)."""
        if self._closed:
            return
        self._closed = True
        self._rx_queue.clear()
        if self._ep0_hung:
            # Skip EP0 RESET and release_fn()/dispose_resources() while a hung
            # EP0 watchdog thread is still blocked in libusb on this handle.
            self._release_fn = None
            return
        try:
            with self._ctrl_lock:
                ctrl_transfer_bounded(
                    self._dev,
                    USB_REQ_VENDOR_IFACE_OUT,
                    GS_USB_BREQ_MODE,
                    self.channel & 0xFFFF,
                    0,
                    _MODE_STRUCT.pack(GS_CAN_MODE_RESET, 0),
                    timeout_ms=300,
                    hard_timeout_s=self._ep0_hard_timeout_s if self._ep0_hard_timeout_s is not None else 1.0,
                )
        except UsbControlTransferHungError as exc:
            # Skip release()/dispose_resources() if EP0 is hung to avoid concurrent libusb_close UAF.
            logger.warning("%s", exc)
            self._ep0_hung = True
            self._release_fn = None
            return
        except Exception:
            pass
        if self._release_fn is not None:
            rel = self._release_fn
            self._release_fn = None
            try:
                rel()
            except Exception:
                pass

    def close(self) -> None:
        self.shutdown()


__all__ = [
    "CAN_EFF_FLAG",
    "CAN_EFF_MASK",
    "CAN_ERR_FLAG",
    "CAN_RTR_FLAG",
    "CAN_SFF_MASK",
    "GS_CAN_FEATURE_BATCH_RX",
    "GS_CAN_FEATURE_PAD_PKTS_TO_MAX_PKT_SIZE",
    "GS_CAN_MODE_HW_TIMESTAMP",
    "GS_CAN_MODE_LOOP_BACK",
    "GS_CAN_MODE_NORMAL",
    "GS_CAN_MODE_RESET",
    "GS_CAN_MODE_START",
    "GS_USB_BATCH_RX_READ_SIZE",
    "GS_USB_BREQ_BITTIMING",
    "GS_USB_BREQ_BT_CONST",
    "GS_USB_BREQ_HOST_FORMAT",
    "GS_USB_BREQ_MODE",
    "GS_USB_ENDPOINT_IN",
    "GS_USB_ENDPOINT_OUT",
    "GS_USB_NONE_ECHO_ID",
    "GS_USB_VID_PIDS",
    "GsUsbCapability",
    "GsUsbFrame",
    "NativeGsUsbBus",
    "UsbControlTransferHungError",
    "candidate_gs_usb_devices",
    "compute_gs_usb_bittiming",
    "ctrl_transfer_bounded",
    "ensure_pyusb_libusb_backend",
    "find_gs_usb_devices",
    "read_usb_product_safe",
]
