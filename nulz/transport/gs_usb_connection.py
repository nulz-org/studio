"""Active native USB ``gs_usb`` / ``candleLight`` ``TransportConnection``."""

from __future__ import annotations

import contextlib
import time
from typing import TYPE_CHECKING, Any

from nulz.model import FrameRecord
from nulz.transport import gs_usb_defs as _gs_defs
from nulz.transport.base import (
    TransportConfig,
    TransportConnection,
    TransportError,
)
from nulz.transport.isotp import IsoTpTimeoutError

if TYPE_CHECKING:
    from collections.abc import Callable


def _is_ep0_hung_error(exc: BaseException) -> bool:
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, _gs_defs.UsbControlTransferHungError):
            return True
        cur = cur.__cause__
    return False


class GsUsbConnection(TransportConnection):
    """Active ``nulz-gsusb`` connection supporting raw CAN and native ``candleLight`` ISO-TP."""

    def __init__(
        self,
        config: TransportConfig,
        *,
        bus_factory: Callable[..., Any] | None = None,
    ) -> None:
        super().__init__(config)
        self._bus_factory = bus_factory
        self._bus: Any = None
        self._candlelight_isotp_info: Any = None
        self._candlelight_isotp: Any = None
        self._candlelight_isotp_pair: tuple[int, int, bool] | None = None

    @property
    def bus(self) -> Any:  # noqa: ANN401
        return self._bus

    @property
    def supports_nonblocking_burst_drain(self) -> bool:
        # gs_usb is a synchronous libusb Bulk IN transport with no OS ring buffer;
        # calling recv(0.0) triggers a 1 ms USB transfer that cancels mid-flight on
        # VirtualHere/USB boundaries and eats live CAN frames.
        return False

    @property
    def hardware_isotp_max_pdu_size(self) -> int | None:
        """Return max hardware ISO-TP PDU size when backed by patched ``candleLight`` firmware."""
        info = self._candlelight_isotp_info
        if not self._open or self.config.listen_only or info is None:
            return None
        max_pdu = getattr(info, "max_pdu_size", None)
        return (
            int(max_pdu)
            if isinstance(max_pdu, int) and not isinstance(max_pdu, bool) and max_pdu >= 8
            else None
        )

    @property
    def hardware_isotp_pad_byte(self) -> int | None:
        """Patched ``candleLight`` hardware ISO-TP uses fixed 0x00 frame padding."""
        return 0x00 if self.hardware_isotp_max_pdu_size is not None else None

    @property
    def prefers_atomic_isotp_request(self) -> bool:
        """Return True when ``candleLight`` hardware ISO-TP handles atomic requests + NRC 0x78."""
        info = self._candlelight_isotp_info
        if not self._open or self.config.listen_only or info is None:
            return False
        return bool(int(getattr(info, "features", 0)) & _gs_defs.GS_ISOTP_FEAT_NRC78)

    @property
    def handles_nrc78_in_atomic_request(self) -> bool:
        """Return True when atomic ``request_isotp()`` handles NRC 0x78 internally in firmware."""
        return self.prefers_atomic_isotp_request

    def _mark_bus_ep0_hung(self) -> None:
        if self._bus is not None and hasattr(self._bus, "_ep0_hung"):
            self._bus._ep0_hung = True  # noqa: SLF001

    def _disarm_candlelight_isotp(self) -> None:
        hw = self._candlelight_isotp
        self._candlelight_isotp = None
        self._candlelight_isotp_pair = None
        if hw is not None:
            with contextlib.suppress(Exception):
                hw.close()
            if getattr(hw, "_ep0_hung", False):
                self._mark_bus_ep0_hung()
            clear_q = getattr(self._bus, "clear_rx_queue", None)
            if callable(clear_q):
                with contextlib.suppress(Exception):
                    clear_q()

    def _ensure_candlelight_isotp(
        self, tx_id: int, rx_id: int, *, is_extended_id: bool = False
    ) -> Any:  # noqa: ANN401
        if not self._open or self._bus is None:
            raise TransportError("CAN bus is not open")
        if self.config.listen_only:
            raise TransportError("cannot transmit in listen-only mode")
        info = self._candlelight_isotp_info
        if info is None:
            raise NotImplementedError(
                f"{type(self).__name__} does not support native ISO-TP on this adapter"
            )
        eff_ext = bool(is_extended_id) or int(tx_id) > 0x7FF or int(rx_id) > 0x7FF
        target = (int(tx_id), int(rx_id), eff_ext)
        if self._candlelight_isotp is not None and self._candlelight_isotp_pair == target:
            return self._candlelight_isotp
        if self._candlelight_isotp is not None:
            self._disarm_candlelight_isotp()
        usb_dev = getattr(self._bus, "usb_dev", None)
        if usb_dev is None:
            raise TransportError("gs_usb hardware handle unavailable for hardware ISO-TP")
        try:
            hw = _gs_defs.CandleLightIsoTpTransport(
                usb_dev,
                info=info,
                channel=0,
                tx_id=target[0],
                rx_id=target[1],
                is_extended_id=target[2],
                manage_bus=False,
                ep0_hard_timeout_s=getattr(self._bus, "_ep0_hard_timeout_s", None),
            )
        except Exception as exc:
            if _is_ep0_hung_error(exc):
                self._mark_bus_ep0_hung()
            raise
        self._candlelight_isotp = hw
        self._candlelight_isotp_pair = target
        return hw

    def _verify_hardware_listen_only(self) -> None:
        dev_flags = getattr(self._bus, "device_flags", None)
        listen_only_ok = (
            isinstance(dev_flags, int)
            and not isinstance(dev_flags, bool)
            and bool(dev_flags & _gs_defs.GS_CAN_MODE_LISTEN_ONLY)
        )
        if not listen_only_ok:
            bus_to_close: Any = self._bus
            self._bus = None
            with contextlib.suppress(Exception):
                bus_to_close.shutdown()
            raise TransportError(
                "gs_usb adapter firmware does not support hardware listen-only mode"
            )

    def _probe_isotp_on_open(self) -> None:
        try:
            self._candlelight_isotp_info = _gs_defs.probe_gs_usb_hardware_isotp(
                self._bus, channel=0
            )
        except _gs_defs.UsbControlTransferHungError as exc:
            self._mark_bus_ep0_hung()
            bus: Any = self._bus
            self._bus = None
            self._open = False
            if bus is not None:
                with contextlib.suppress(Exception):
                    bus.shutdown()
            raise TransportError(str(exc)) from exc

    def open(self) -> None:
        if self._open:
            return
        ch = self.config.channel.strip()
        if not ch:
            raise TransportError("gs_usb channel is empty")
        bus_opt = self.config.option("bus")
        addr_opt = self.config.option("address")
        factory = self._bus_factory or _gs_defs.NativeGsUsbBus
        try:
            open_kwargs: dict[str, Any] = {
                "channel": ch,
                "bitrate": int(self.config.bitrate),
                "bus": int(bus_opt) if bus_opt is not None else None,
                "address": int(addr_opt) if addr_opt is not None else None,
                "receive_own_messages": False,
            }
            if self.config.listen_only:
                open_kwargs["flags"] = (
                    _gs_defs.GS_CAN_MODE_LISTEN_ONLY | _gs_defs.GS_CAN_MODE_HW_TIMESTAMP
                )
            self._bus = factory(**open_kwargs)
        except TransportError:
            raise
        except Exception as exc:
            raise TransportError(f"gs_usb initialization failed: {exc}") from exc
        if self.config.listen_only:
            self._verify_hardware_listen_only()
        self._open = True
        if not self.config.listen_only:
            self._probe_isotp_on_open()

    def close(self) -> None:
        self._disarm_candlelight_isotp()
        self._candlelight_isotp_info = None
        bus = self._bus
        self._bus = None
        self._open = False
        if bus is not None:
            try:
                bus.shutdown()
            except Exception as exc:
                raise TransportError(f"shutdown failed: {exc}") from exc

    def flush(self) -> None:
        hw = self._candlelight_isotp
        if hw is not None:
            hw.flush()
            return
        clear_q = getattr(self._bus, "clear_rx_queue", None)
        if callable(clear_q):
            clear_q()

    def ensure_isotp_flow_control_filter(
        self, tx_id: int, rx_id: int, *, is_extended_id: bool = False
    ) -> None:
        """Arm or reconfigure ``candleLight`` hardware ISO-TP for ``(tx_id, rx_id)``."""
        self._ensure_candlelight_isotp(tx_id, rx_id, is_extended_id=is_extended_id)

    def send_isotp(
        self,
        tx_id: int,
        payload: bytes,
        *,
        is_extended_id: bool = False,
        timeout_s: float = 1.0,
    ) -> None:
        rx_id = (
            self._candlelight_isotp_pair[1] if self._candlelight_isotp_pair is not None else 0x7E8
        )
        hw = self._ensure_candlelight_isotp(tx_id, rx_id, is_extended_id=is_extended_id)
        hw.send_only(bytes(payload), timeout_s=max(0.05, float(timeout_s)))

    def recv_isotp(self, rx_id: int, *, timeout_s: float = 1.0) -> bytes | None:
        cur = self._candlelight_isotp_pair
        tx_id = cur[0] if cur is not None else 0x7E0
        is_ext = cur[2] if cur is not None else False
        hw = self._ensure_candlelight_isotp(tx_id, rx_id, is_extended_id=is_ext)
        try:
            return bytes(hw.recv_only(timeout_s=max(0.05, float(timeout_s))))
        except IsoTpTimeoutError:
            return None

    def request_isotp(
        self,
        tx_id: int,
        rx_id: int,
        payload: bytes,
        *,
        is_extended_id: bool = False,
        timeout_s: float = 2.0,
    ) -> bytes:
        """Execute an atomic hardware ISO-TP exchange on patched ``candleLight`` firmware."""
        hw = self._ensure_candlelight_isotp(tx_id, rx_id, is_extended_id=is_extended_id)
        return bytes(hw.request(bytes(payload), timeout_s=max(0.05, float(timeout_s))))

    def recv_frame(self, timeout_s: float = 0.1) -> FrameRecord | None:
        self._disarm_candlelight_isotp()
        bus = self._bus
        if bus is None:
            raise TransportError("CAN bus is not open")
        timeout_val = max(0.0, float(timeout_s))
        deadline = time.monotonic() + timeout_val
        skipped = 0
        while True:
            rem = 0.0 if timeout_val == 0.0 else max(0.02, deadline - time.monotonic())
            msg = bus.recv(timeout=rem)
            if msg is None:
                return None
            # Some firmware/drivers emit hardware TX echoes with is_rx=False
            # even when receive_own_messages=False.
            if getattr(msg, "is_rx", True) is False:
                skipped += 1
                if timeout_val > 0.0:
                    if time.monotonic() >= deadline:
                        return None
                elif skipped >= 64:
                    return None
                continue
            raw_data = msg.data
            data = raw_data if type(raw_data) is bytes else bytes(raw_data)
            return FrameRecord(
                arbitration_id=int(msg.arbitration_id),
                data=data,
                timestamp=float(getattr(msg, "timestamp", 0.0) or 0.0),
                received_monotonic=time.monotonic(),
                is_extended_id=bool(getattr(msg, "is_extended_id", False)),
                is_remote_frame=bool(getattr(msg, "is_remote_frame", False)),
                is_error_frame=bool(getattr(msg, "is_error_frame", False)),
                dlc=getattr(msg, "dlc", len(data)),
            )

    def send_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
        timeout_s: float = 0.1,
    ) -> None:
        self._disarm_candlelight_isotp()
        bus = self._bus
        if bus is None:
            raise TransportError("CAN bus is not open")
        if self.config.listen_only:
            raise TransportError("cannot transmit in listen-only mode")
        bus.send_frame(
            int(can_id),
            bytes(data),
            is_extended_id=bool(is_extended_id),
            is_remote_frame=bool(is_remote_frame),
            timeout_s=timeout_s,
        )


__all__ = ["GsUsbConnection"]
