"""Thin low-level ``nulz.transport`` adapter over the shared ``nulz-gsusb`` package.

Re-exports ``nulz_gsusb`` symbols and adapts ``GsUsbError`` exceptions into
``nulz.transport`` error types. Imports ``nulz_gsusb`` gracefully so minimal
environments without USB dependencies can still import ``nulz.transport``.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from nulz.transport.base import TransportError
from nulz.transport.isotp import IsoTpError, IsoTpTimeoutError

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz_gsusb import GsUsbFrame as _RealGsUsbFrame

try:
    import nulz_gsusb as _gs
except ImportError:  # pragma: no cover - minimal Qt-only environments
    _gs = None  # type: ignore[assignment]

logger = logging.getLogger("nulz.transport.gs_usb")


def has_nulz_gsusb() -> bool:
    """Return True when the optional ``nulz-gsusb`` package is importable."""
    return _gs is not None


if _gs is not None:
    CAN_EFF_FLAG = _gs.CAN_EFF_FLAG
    CAN_EFF_MASK = _gs.CAN_EFF_MASK
    CAN_ERR_FLAG = _gs.CAN_ERR_FLAG
    CAN_RTR_FLAG = _gs.CAN_RTR_FLAG
    CAN_SFF_MASK = _gs.CAN_SFF_MASK
    GS_CAN_FEATURE_BATCH_RX = _gs.GS_CAN_FEATURE_BATCH_RX
    GS_CAN_FEATURE_LISTEN_ONLY = getattr(_gs, "GS_CAN_FEATURE_LISTEN_ONLY", 1 << 0)
    GS_CAN_FEATURE_PAD_PKTS_TO_MAX_PKT_SIZE = _gs.GS_CAN_FEATURE_PAD_PKTS_TO_MAX_PKT_SIZE
    GS_CAN_MODE_HW_TIMESTAMP = _gs.GS_CAN_MODE_HW_TIMESTAMP
    GS_CAN_MODE_LISTEN_ONLY = getattr(_gs, "GS_CAN_MODE_LISTEN_ONLY", 1 << 0)
    GS_CAN_MODE_LOOP_BACK = _gs.GS_CAN_MODE_LOOP_BACK
    GS_CAN_MODE_NORMAL = _gs.GS_CAN_MODE_NORMAL
    GS_CAN_MODE_RESET = _gs.GS_CAN_MODE_RESET
    GS_CAN_MODE_START = _gs.GS_CAN_MODE_START
    GS_ISOTP_FEAT_NRC78 = _gs.GS_ISOTP_FEAT_NRC78
    GS_USB_BATCH_RX_READ_SIZE = _gs.GS_USB_BATCH_RX_READ_SIZE
    GS_USB_BREQ_BITTIMING = _gs.GS_USB_BREQ_BITTIMING
    GS_USB_BREQ_BT_CONST = _gs.GS_USB_BREQ_BT_CONST
    GS_USB_BREQ_HOST_FORMAT = _gs.GS_USB_BREQ_HOST_FORMAT
    GS_USB_BREQ_MODE = _gs.GS_USB_BREQ_MODE
    GS_USB_ENDPOINT_IN = _gs.GS_USB_ENDPOINT_IN
    GS_USB_ENDPOINT_OUT = _gs.GS_USB_ENDPOINT_OUT
    GS_USB_NONE_ECHO_ID = _gs.GS_USB_NONE_ECHO_ID
    GS_USB_VID_PIDS = _gs.GS_USB_VID_PIDS
    CandleLightIsoTpInfo = _gs.CandleLightIsoTpInfo
    GsUsbCapability = _gs.GsUsbCapability
    GsUsbFrame = _gs.GsUsbFrame
    UsbControlTransferHungError = _gs.UsbControlTransferHungError
    ctrl_transfer_bounded = _gs.ctrl_transfer_bounded
    ensure_pyusb_libusb_backend = _gs.ensure_pyusb_libusb_backend
    find_gs_usb_devices = _gs.find_gs_usb_devices
    read_usb_product_safe = _gs.read_usb_product_safe
    _GsUsbDisconnectedError: type[Exception] = _gs.GsUsbDisconnectedError
    _GsUsbError: type[Exception] = _gs.GsUsbError
    _GsUsbTimeoutError: type[Exception] = _gs.GsUsbTimeoutError

    _ISOTP_PROTOCOL_ERROR_MARKERS: tuple[str, ...] = (
        "candlelight hw iso-tp error:",
        "iso-tp pdu length",
        "candlelight iso-tp payload truncated",
        "invalid candlelight iso-tp response magic",
        "truncated candlelight iso-tp response",
        "cannot send empty diagnostic pdu",
    )

    def _translate_gs_usb_isotp_error(exc: Exception) -> Exception:
        if isinstance(exc, (_GsUsbDisconnectedError, UsbControlTransferHungError)):
            return TransportError(str(exc))
        if isinstance(exc, _GsUsbTimeoutError):
            return IsoTpTimeoutError(str(exc))
        if isinstance(exc, _GsUsbError):
            lower = str(exc).lower()
            if any(marker in lower for marker in _ISOTP_PROTOCOL_ERROR_MARKERS):
                return IsoTpError(str(exc))
            return TransportError(str(exc))
        return exc

    class CandleLightIsoTpTransport(_gs.CandleLightIsoTpTransport):
        """``nulz_gsusb.CandleLightIsoTpTransport`` mapping errors to ``nulz.transport`` types."""

        def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
            try:
                super().__init__(*args, **kwargs)
            except _GsUsbError as exc:
                raise TransportError(str(exc)) from exc

        def request(self, pdu: bytes, *, timeout_s: float = 2.0) -> bytes:
            try:
                return super().request(pdu, timeout_s=timeout_s)
            except _GsUsbError as exc:
                raise _translate_gs_usb_isotp_error(exc) from exc

        def send_only(self, pdu: bytes, *, timeout_s: float = 2.0) -> None:
            try:
                super().send_only(pdu, timeout_s=timeout_s)
            except _GsUsbError as exc:
                raise _translate_gs_usb_isotp_error(exc) from exc

        def recv_only(self, *, timeout_s: float = 2.0) -> bytes:
            try:
                return super().recv_only(timeout_s=timeout_s)
            except _GsUsbError as exc:
                raise _translate_gs_usb_isotp_error(exc) from exc

    class NativeGsUsbBus(_gs.NativeGsUsbBus):
        """``nulz_gsusb.NativeGsUsbBus`` raising ``TransportError`` on USB/CAN failures."""

        def __init__(
            self,
            *args: Any,  # noqa: ANN401
            find_fn: Callable[..., list[Any]] | None = None,
            **kwargs: Any,  # noqa: ANN401
        ) -> None:
            if find_fn is None and kwargs.get("device") is None:
                find_fn = find_gs_usb_devices
            try:
                super().__init__(*args, find_fn=find_fn, **kwargs)
            except _GsUsbError as exc:
                raise TransportError(str(exc)) from exc

        def _configure_and_start(self, *, flags: int | None) -> None:
            if (
                flags is not None
                and (int(flags) & GS_CAN_MODE_LISTEN_ONLY)
                and not (int(self.capability.feature) & GS_CAN_FEATURE_LISTEN_ONLY)
            ):
                raise TransportError(
                    "gs_usb adapter firmware does not support hardware listen-only mode"
                )
            super()._configure_and_start(flags=flags)

        def _recover_ep1_after_timeout(self) -> None:
            try:
                super()._recover_ep1_after_timeout()
            except _GsUsbError as exc:
                raise TransportError(str(exc)) from exc

        def send_frame(  # noqa: PLR0913
            self,
            can_id: int,
            data: bytes,
            *,
            is_extended_id: bool = False,
            is_remote_frame: bool = False,
            is_error_frame: bool = False,
            timeout_s: float | None = 1.0,
        ) -> None:
            try:
                super().send_frame(
                    can_id,
                    data,
                    is_extended_id=is_extended_id,
                    is_remote_frame=is_remote_frame,
                    is_error_frame=is_error_frame,
                    timeout_s=timeout_s,
                )
            except _GsUsbError as exc:
                raise TransportError(str(exc)) from exc

        def recv(self, timeout: float | None = None) -> _RealGsUsbFrame | None:
            try:
                return super().recv(timeout=timeout)
            except _GsUsbError as exc:
                raise TransportError(str(exc)) from exc
else:  # pragma: no cover - minimal Qt-only environments
    CAN_EFF_FLAG = 0x80000000
    CAN_EFF_MASK = 0x1FFFFFFF
    CAN_ERR_FLAG = 0x20000000
    CAN_RTR_FLAG = 0x40000000
    CAN_SFF_MASK = 0x000007FF
    GS_CAN_FEATURE_BATCH_RX = 1 << 24
    GS_CAN_FEATURE_LISTEN_ONLY = 1 << 0
    GS_CAN_FEATURE_PAD_PKTS_TO_MAX_PKT_SIZE = 1 << 7
    GS_CAN_MODE_HW_TIMESTAMP = 1 << 4
    GS_CAN_MODE_LISTEN_ONLY = 1 << 0
    GS_CAN_MODE_LOOP_BACK = 1 << 1
    GS_CAN_MODE_NORMAL = 0
    GS_CAN_MODE_RESET = 0
    GS_CAN_MODE_START = 1
    GS_ISOTP_FEAT_NRC78 = 1 << 1
    GS_USB_BATCH_RX_READ_SIZE = 512
    GS_USB_BREQ_BITTIMING = 0x01
    GS_USB_BREQ_BT_CONST = 0x04
    GS_USB_BREQ_HOST_FORMAT = 0x00
    GS_USB_BREQ_MODE = 0x02
    GS_USB_ENDPOINT_IN = 0x81
    GS_USB_ENDPOINT_OUT = 0x02
    GS_USB_NONE_ECHO_ID = 0xFFFFFFFF
    GS_USB_VID_PIDS = ((0x1D50, 0x606F), (0x1209, 0x2323), (0x1CD2, 0x606F), (0x16D0, 0x10B8))

    class UsbControlTransferHungError(TimeoutError):  # type: ignore[no-redef]
        pass

    class CandleLightIsoTpInfo:  # type: ignore[no-redef]
        pass

    class GsUsbCapability:  # type: ignore[no-redef]
        pass

    class GsUsbFrame:  # type: ignore[no-redef]
        pass

    class _GsUsbError(RuntimeError):
        pass

    class _GsUsbTimeoutError(_GsUsbError):
        pass

    class _GsUsbDisconnectedError(_GsUsbError):
        pass

    class CandleLightIsoTpTransport:  # type: ignore[no-redef]
        def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
            _ = (args, kwargs)
            raise TransportError("nulz-gsusb is not installed")

    class NativeGsUsbBus:  # type: ignore[no-redef]
        def __init__(self, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401
            _ = (args, kwargs)
            raise TransportError("nulz-gsusb is not installed")

    def ensure_pyusb_libusb_backend() -> bool:
        return False

    def find_gs_usb_devices(*, bus: int | None = None, address: int | None = None) -> list[Any]:
        _ = (bus, address)
        raise TransportError("nulz-gsusb is not installed")

    def ctrl_transfer_bounded(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        _ = (args, kwargs)
        raise TransportError("nulz-gsusb is not installed")

    def read_usb_product_safe(*args: Any, **kwargs: Any) -> tuple[str, bool]:  # noqa: ANN401
        _ = (args, kwargs)
        return "", False


def probe_gs_usb_hardware_isotp(bus: object, *, channel: int = 0) -> CandleLightIsoTpInfo | None:
    """Probe an open ``NativeGsUsbBus`` for patched ``candleLight`` hardware ISO-TP support."""
    if _gs is None:
        return None
    usb_dev = getattr(bus, "usb_dev", None)
    if usb_dev is None:
        return None
    return _gs.probe_candlelight_isotp_checked(
        usb_dev,
        channel=channel,
        hard_timeout_s=getattr(bus, "_ep0_hard_timeout_s", None),
    )


def candidate_gs_usb_devices(
    channel: str | int = "0",
    *,
    bus: int | None = None,
    address: int | None = None,
    find_fn: Callable[..., list[Any]] | None = None,
) -> tuple[list[Any], int]:
    """Resolve ``channel`` into ``(devices, target_live_index)`` using ``TransportError``."""
    if _gs is None:
        raise TransportError("nulz-gsusb is not installed")
    try:
        return _gs.candidate_gs_usb_devices(
            channel,
            bus=bus,
            address=address,
            find_fn=find_fn or find_gs_usb_devices,
        )
    except _GsUsbError as exc:
        raise TransportError(str(exc)) from exc


def compute_gs_usb_bittiming(  # noqa: PLR0913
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
    """Compute ``(prop_seg, phase_seg1, phase_seg2, sjw, brp)`` using ``TransportError``."""
    if _gs is None:
        raise TransportError("nulz-gsusb is not installed")
    try:
        return _gs.compute_gs_usb_bittiming(
            fclk_can,
            bitrate,
            tseg1_min=tseg1_min,
            tseg1_max=tseg1_max,
            tseg2_min=tseg2_min,
            tseg2_max=tseg2_max,
            sjw_max=sjw_max,
            brp_min=brp_min,
            brp_max=brp_max,
            brp_inc=brp_inc,
            target_sample_point=target_sample_point,
        )
    except _GsUsbError as exc:
        raise TransportError(str(exc)) from exc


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
    "GsUsbFrame",
    "NativeGsUsbBus",
    "UsbControlTransferHungError",
    "candidate_gs_usb_devices",
    "compute_gs_usb_bittiming",
    "ctrl_transfer_bounded",
    "ensure_pyusb_libusb_backend",
    "find_gs_usb_devices",
    "has_nulz_gsusb",
    "probe_gs_usb_hardware_isotp",
    "read_usb_product_safe",
]
