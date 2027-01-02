"""SAE J2534-1 PassThru active connection supporting CAN, ISO15765, and K-Line."""

from __future__ import annotations

import contextlib
import ctypes
import struct
import time
from collections import deque
from typing import TYPE_CHECKING, Any

from nulz.model import DEFAULT_BITRATE, FrameRecord
from nulz.transport.base import (
    TransportConfig,
    TransportConnection,
    TransportError,
    UnsupportedProtocolError,
)
from nulz.transport.j2534_defs import (
    _J2534_CAN_BATCH_SIZE,
    J2534_CAN_29BIT_ID,
    J2534_CFG_DATA_RATE,
    J2534_CFG_LOOPBACK,
    J2534_CFG_P1_MAX,
    J2534_CFG_P3_MIN,
    J2534_CFG_P4_MIN,
    J2534_ERR_BUFFER_EMPTY,
    J2534_ERR_BUFFER_FULL,
    J2534_ERR_BUFFER_OVERFLOW,
    J2534_ERR_TIMEOUT,
    J2534_FLOW_CONTROL_FILTER,
    J2534_IOCTL_CLEAR_RX_BUFFER,
    J2534_IOCTL_CLEAR_TX_BUFFER,
    J2534_IOCTL_FAST_INIT,
    J2534_IOCTL_FIVE_BAUD_INIT,
    J2534_IOCTL_READ_VBATT,
    J2534_IOCTL_SET_CONFIG,
    J2534_ISO9141_NO_CHECKSUM,
    J2534_ISO15765_FRAME_PAD,
    J2534_KLINE_DEFAULT_BAUDRATE,
    J2534_PASS_FILTER,
    J2534_PROTOCOL_CAN,
    J2534_PROTOCOL_ISO9141,
    J2534_PROTOCOL_ISO14230,
    J2534_PROTOCOL_ISO15765,
    J2534_PROTOCOL_NAMES,
    J2534_RX_IGNORE_MASK,
    J2534_STATUS_NOERROR,
    PASSTHRU_MSG,
    SBYTE_ARRAY,
    SCONFIG,
    SCONFIG_LIST,
    J2534Error,
    _extract_msg_bytes,
    _make_passthru_msg,
    _parse_int_option,
    _resolve_j2534_protocol,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence


def _load_default_j2534_api(dll_path: str) -> Any:  # noqa: ANN401
    from nulz.transport.j2534 import _default_j2534_api_loader  # noqa: PLC0415

    return _default_j2534_api_loader(dll_path)


class J2534Connection(TransportConnection):
    """Active SAE J2534-1 PassThru connection supporting CAN, ISO15765, and ISO9141/K-Line."""

    supports_non_intrusive_vbatt: bool = True

    def __init__(
        self,
        config: TransportConfig,
        *,
        dll_loader: Callable[[str], Any] | None = None,
    ) -> None:
        super().__init__(config)
        self._dll_loader = dll_loader or _load_default_j2534_api
        self._api: Any = None
        self._device_id: int | None = None
        self._channel_id: int | None = None
        self._protocol_id: int = J2534_PROTOCOL_CAN
        self._filter_ids: list[int] = []
        self._isotp_fc_pairs: set[tuple[int, int, bool]] = set()
        self._can_rx_queue: deque[FrameRecord] = deque()
        self._rx_overflow_count: int = 0
        self._kline_rx_buf = bytearray()
        self._last_rx_checksum_present: bool | None = None

    @property
    def last_rx_checksum_present(self) -> bool | None:
        """Whether the most recent K-Line RX message explicitly included a trailing checksum."""
        return self._last_rx_checksum_present

    def _extract_kline_rx_bytes(self, msg: PASSTHRU_MSG) -> bytes:
        size = min(int(msg.DataSize), 4128)
        extra = int(msg.ExtraDataIndex)
        if self._protocol_id in (J2534_PROTOCOL_ISO9141, J2534_PROTOCOL_ISO14230):
            if 0 < extra < size:
                if size - extra == 1:
                    self._last_rx_checksum_present = True
                    return bytes(msg.Data[:size])
                self._last_rx_checksum_present = False
                return bytes(msg.Data[:extra])
            self._last_rx_checksum_present = None
            return bytes(msg.Data[:size])
        return _extract_msg_bytes(msg)

    @property
    def rx_overflow_count(self) -> int:
        return self._rx_overflow_count

    def is_transient_error(self, error: Exception) -> bool:
        """Treat J2534 RX/TX queue overflow, empty, timeout, and full statuses as recoverable."""
        return isinstance(error, J2534Error) and error.status in (
            J2534_ERR_BUFFER_OVERFLOW,
            J2534_ERR_BUFFER_EMPTY,
            J2534_ERR_TIMEOUT,
            J2534_ERR_BUFFER_FULL,
        )

    @property
    def protocol_id(self) -> int:
        return self._protocol_id

    @property
    def hardware_isotp_pad_byte(self) -> int | None:
        """J2534-1 ISO15765 enforces fixed 0x00 frame padding via J2534_ISO15765_FRAME_PAD."""
        return 0x00 if self._protocol_id == J2534_PROTOCOL_ISO15765 else None

    @property
    def device_id(self) -> int | None:
        return self._device_id

    @property
    def channel_id(self) -> int | None:
        return self._channel_id

    @property
    def has_hardware_checksum(self) -> bool:
        """Return True when J2534 DLL appends/validates ISO 9141/14230 checksums automatically."""
        if self._protocol_id not in (J2534_PROTOCOL_ISO9141, J2534_PROTOCOL_ISO14230):
            return False
        return not bool(self.config.option("no_checksum", default=False))

    def _last_error_text(self) -> str:
        if self._api is None or not hasattr(self._api, "PassThruGetLastError"):
            return ""
        with contextlib.suppress(Exception):
            buf = ctypes.create_string_buffer(80)
            if self._api.PassThruGetLastError(buf) == J2534_STATUS_NOERROR:
                return str(buf.value.decode("latin1", errors="replace")).strip()
        return ""

    def _check(self, call_name: str, status: int) -> None:
        if status != J2534_STATUS_NOERROR:
            raise J2534Error(call_name, status, self._last_error_text())

    def _require_channel(self) -> tuple[Any, int]:
        api = self._api
        ch_id = self._channel_id
        if api is None or ch_id is None:
            raise TransportError("J2534 channel is not open")
        return api, ch_id

    def _compute_connect_params(self) -> tuple[int, int]:
        connect_flags = _parse_int_option(self.config.option("connect_flags", 0), 0)
        if self.config.option("extended_id", default=False):
            connect_flags |= J2534_CAN_29BIT_ID
        is_kline = self._protocol_id in (J2534_PROTOCOL_ISO9141, J2534_PROTOCOL_ISO14230)
        if is_kline and self.config.option("no_checksum", default=False):
            connect_flags |= J2534_ISO9141_NO_CHECKSUM

        raw_baud = int(self.config.bitrate or 0)
        if is_kline:
            baudrate = (
                J2534_KLINE_DEFAULT_BAUDRATE
                if raw_baud <= 0 or raw_baud == DEFAULT_BITRATE
                else raw_baud
            )
        else:
            baudrate = raw_baud if raw_baud > 0 else DEFAULT_BITRATE
        return connect_flags, baudrate

    def open(self) -> None:
        if self._open:
            return
        dll_path = str(self.config.option("dll_path") or self.config.channel).strip()
        if not dll_path:
            raise TransportError("J2534 DLL path (channel) is empty")

        proto_key = _resolve_j2534_protocol(self.config.interface, self.config.protocol)
        if proto_key not in J2534_PROTOCOL_NAMES:
            raise UnsupportedProtocolError(f"unsupported J2534 protocol: {proto_key!r}")
        self._protocol_id = J2534_PROTOCOL_NAMES[proto_key]
        if self._protocol_id == J2534_PROTOCOL_ISO15765 and self.config.listen_only:
            raise TransportError(
                "J2534 ISO15765 cannot open in listen-only mode "
                "(hardware installs TX Flow Control filter)"
            )

        try:
            self._api = self._dll_loader(dll_path)
        except TransportError:
            raise
        except Exception as exc:
            raise TransportError(f"failed to load J2534 DLL {dll_path!r}: {exc}") from exc

        dev_id = ctypes.c_uint32(0)
        ch_id = ctypes.c_uint32(0)
        connect_flags, baudrate = self._compute_connect_params()
        try:
            self._check("PassThruOpen", self._api.PassThruOpen(None, ctypes.byref(dev_id)))
            self._device_id = int(dev_id.value)
            self._check(
                "PassThruConnect",
                self._api.PassThruConnect(
                    self._device_id,
                    self._protocol_id,
                    connect_flags,
                    baudrate,
                    ctypes.byref(ch_id),
                ),
            )
            self._channel_id = int(ch_id.value)
            self._install_default_filters()
            self._open = True
        except Exception:
            self.close()
            raise

    def _install_default_filters(self) -> None:
        api, ch_id = self._require_channel()
        if self._protocol_id == J2534_PROTOCOL_CAN:
            tx_flags = J2534_CAN_29BIT_ID if self.config.option("extended_id", default=False) else 0
            mask = _make_passthru_msg(J2534_PROTOCOL_CAN, b"\x00\x00\x00\x00", tx_flags=tx_flags)
            pattern = _make_passthru_msg(J2534_PROTOCOL_CAN, b"\x00\x00\x00\x00", tx_flags=tx_flags)
            fid = ctypes.c_uint32(0)
            self._check(
                "PassThruStartMsgFilter",
                api.PassThruStartMsgFilter(
                    ch_id,
                    J2534_PASS_FILTER,
                    ctypes.byref(mask),
                    ctypes.byref(pattern),
                    None,
                    ctypes.byref(fid),
                ),
            )
            self._filter_ids.append(int(fid.value))
        elif self._protocol_id == J2534_PROTOCOL_ISO15765:
            tx_id = _parse_int_option(self.config.option("isotp_tx_id", 0x7E0), 0x7E0)
            rx_id = _parse_int_option(self.config.option("isotp_rx_id", 0x7E8), 0x7E8)
            is_ext = bool(self.config.option("extended_id", default=False))
            self.add_isotp_flow_control_filter(tx_id, rx_id, is_extended_id=is_ext)
        elif self._protocol_id in (J2534_PROTOCOL_ISO9141, J2534_PROTOCOL_ISO14230):
            mask = _make_passthru_msg(self._protocol_id, b"\x00")
            pattern = _make_passthru_msg(self._protocol_id, b"\x00")
            fid = ctypes.c_uint32(0)
            self._check(
                "PassThruStartMsgFilter",
                api.PassThruStartMsgFilter(
                    ch_id,
                    J2534_PASS_FILTER,
                    ctypes.byref(mask),
                    ctypes.byref(pattern),
                    None,
                    ctypes.byref(fid),
                ),
            )
            self._filter_ids.append(int(fid.value))

    def add_isotp_flow_control_filter(
        self,
        tx_id: int,
        rx_id: int,
        *,
        is_extended_id: bool = False,
    ) -> int:
        """Install a J2534 FLOW_CONTROL_FILTER for hardware ISO 15765-2 framing."""
        if self.config.listen_only:
            raise TransportError("cannot install ISO-TP flow-control filter in listen-only mode")
        api, ch_id = self._require_channel()
        flags = J2534_ISO15765_FRAME_PAD | (J2534_CAN_29BIT_ID if is_extended_id else 0)
        mask = _make_passthru_msg(J2534_PROTOCOL_ISO15765, b"\xff\xff\xff\xff", tx_flags=flags)
        pattern = _make_passthru_msg(
            J2534_PROTOCOL_ISO15765, struct.pack(">I", int(rx_id)), tx_flags=flags
        )
        fc = _make_passthru_msg(
            J2534_PROTOCOL_ISO15765, struct.pack(">I", int(tx_id)), tx_flags=flags
        )
        fid = ctypes.c_uint32(0)
        self._check(
            "PassThruStartMsgFilter",
            api.PassThruStartMsgFilter(
                ch_id,
                J2534_FLOW_CONTROL_FILTER,
                ctypes.byref(mask),
                ctypes.byref(pattern),
                ctypes.byref(fc),
                ctypes.byref(fid),
            ),
        )
        filter_id = int(fid.value)
        self._filter_ids.append(filter_id)
        self._isotp_fc_pairs.add((int(tx_id), int(rx_id), bool(is_extended_id)))
        return filter_id

    def ensure_isotp_flow_control_filter(
        self,
        tx_id: int,
        rx_id: int,
        *,
        is_extended_id: bool = False,
    ) -> int | None:
        """Install an ISO-TP FLOW_CONTROL_FILTER if not already active on this channel."""
        key = (int(tx_id), int(rx_id), bool(is_extended_id))
        if key in self._isotp_fc_pairs:
            return None
        return self.add_isotp_flow_control_filter(key[0], key[1], is_extended_id=key[2])

    def flush(self) -> None:
        """Clear local RX buffers and hardware J2534 RX/TX queues."""
        self._can_rx_queue.clear()
        self._kline_rx_buf.clear()
        api = self._api
        ch_id = self._channel_id
        if api is None or ch_id is None:
            return
        for ioctl_id in (J2534_IOCTL_CLEAR_RX_BUFFER, J2534_IOCTL_CLEAR_TX_BUFFER):
            with contextlib.suppress(Exception):
                api.PassThruIoctl(ch_id, ioctl_id, None, None)

    def read_battery_voltage(self) -> float:
        """Query J2534 pin-16 battery voltage in Volts via READ_VBATT IOCTL."""
        api = self._api
        dev_id = self._device_id
        if api is None or dev_id is None:
            raise TransportError("J2534 device is not open")
        mv = ctypes.c_uint32(0)
        self._check(
            "PassThruIoctl(READ_VBATT)",
            api.PassThruIoctl(dev_id, J2534_IOCTL_READ_VBATT, None, ctypes.byref(mv)),
        )
        return mv.value / 1000.0

    def close(self) -> None:
        api = self._api
        ch_id = self._channel_id
        dev_id = self._device_id
        self._channel_id = None
        self._device_id = None
        self._filter_ids.clear()
        self._isotp_fc_pairs.clear()
        self._can_rx_queue.clear()
        self._kline_rx_buf.clear()
        self._open = False
        if api is None:
            return
        try:
            if ch_id is not None:
                with contextlib.suppress(Exception):
                    api.PassThruDisconnect(ch_id)
        finally:
            if dev_id is not None:
                with contextlib.suppress(Exception):
                    api.PassThruClose(dev_id)
            close_api = getattr(api, "close_api", None)
            if callable(close_api):
                with contextlib.suppress(Exception):
                    close_api()
            self._api = None

    def _enqueue_can_items(self, items: Sequence[tuple[int, int, bytes]]) -> int:
        """Decode raw J2534 CAN tuples into ``_can_rx_queue``; return skipped count."""
        skipped = 0
        now_mono = time.monotonic()
        for rx_status, ts_us, raw in items:
            if (rx_status & J2534_RX_IGNORE_MASK) or len(raw) < 4:
                skipped += 1
                continue
            arb_id = struct.unpack(">I", raw[:4])[0]
            payload = raw[4:]
            is_ext = bool(rx_status & J2534_CAN_29BIT_ID) or arb_id > 0x7FF
            self._can_rx_queue.append(
                FrameRecord(
                    arbitration_id=arb_id,
                    data=payload,
                    timestamp=ts_us / 1_000_000.0,
                    received_monotonic=now_mono,
                    is_extended_id=is_ext,
                    is_remote_frame=False,
                    is_error_frame=False,
                    dlc=len(payload),
                )
            )
        return skipped

    def _validate_read_status(self, call_name: str, status: int) -> None:
        """Handle SAE J2534-1 PassThruReadMsgs statuses; overflow is non-fatal."""
        if status == J2534_ERR_BUFFER_OVERFLOW:
            self._rx_overflow_count += 1
            return
        if status in (J2534_STATUS_NOERROR, J2534_ERR_BUFFER_EMPTY, J2534_ERR_TIMEOUT):
            return
        self._check(call_name, status)

    def _drain_nonblocking_batch(
        self,
        read_batch: Callable[[int, int, int], tuple[int, list[tuple[int, int, bytes]]]],
        ch_id: int,
        timeout_val: float,
        deadline: float,
        skipped: int,
    ) -> tuple[FrameRecord | None, int, bool]:
        """Drain non-blocking CAN batches. Returns ``(frame, skipped, done)``."""
        while True:
            status, batch = read_batch(ch_id, _J2534_CAN_BATCH_SIZE, 0)
            self._validate_read_status("PassThruReadMsgs", status)
            if not batch:
                return None, skipped, (timeout_val == 0.0)
            skipped += self._enqueue_can_items(batch)
            if self._can_rx_queue:
                return self._can_rx_queue.popleft(), skipped, True
            if timeout_val == 0.0:
                if skipped >= 64:
                    return None, skipped, True
            elif time.monotonic() >= deadline:
                return None, skipped, True

    def _recv_frame_batched(
        self,
        read_batch: Callable[[int, int, int], tuple[int, list[tuple[int, int, bytes]]]],
        ch_id: int,
        timeout_val: float,
        deadline: float,
    ) -> FrameRecord | None:
        skipped = 0
        while True:
            frame, skipped, done = self._drain_nonblocking_batch(
                read_batch, ch_id, timeout_val, deadline, skipped
            )
            if done or frame is not None:
                return frame
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                return None
            status, batch = read_batch(ch_id, 1, max(1, round(rem * 1000.0)))
            self._validate_read_status("PassThruReadMsgs", status)
            if batch:
                skipped += self._enqueue_can_items(batch)
                if self._can_rx_queue:
                    return self._can_rx_queue.popleft()
                if time.monotonic() >= deadline:
                    return None
                continue
            if status == J2534_ERR_TIMEOUT:
                return None
            rem_after = deadline - time.monotonic()
            if rem_after <= 0.0:
                return None
            time.sleep(min(0.005, rem_after))

    def _recv_frame_single(
        self,
        api: Any,  # noqa: ANN401
        ch_id: int,
        timeout_val: float,
        deadline: float,
    ) -> FrameRecord | None:
        skipped = 0
        while True:
            rem_ms = (
                0 if timeout_val == 0.0 else max(1, round((deadline - time.monotonic()) * 1000.0))
            )
            msg = PASSTHRU_MSG()
            num = ctypes.c_uint32(1)
            status = api.PassThruReadMsgs(ch_id, ctypes.byref(msg), ctypes.byref(num), rem_ms)
            self._validate_read_status("PassThruReadMsgs", status)
            if status == J2534_ERR_BUFFER_EMPTY or num.value == 0:
                if status == J2534_ERR_TIMEOUT or timeout_val == 0.0:
                    return None
                rem_after = deadline - time.monotonic()
                if rem_after <= 0.0:
                    return None
                time.sleep(min(0.005, rem_after))
                continue
            skipped += self._enqueue_can_items(
                ((int(msg.RxStatus), int(msg.Timestamp), _extract_msg_bytes(msg)),)
            )
            if self._can_rx_queue:
                return self._can_rx_queue.popleft()
            if (timeout_val > 0.0 and time.monotonic() >= deadline) or (
                timeout_val == 0.0 and skipped >= 64
            ):
                return None

    def recv_frame(self, timeout_s: float = 0.1) -> FrameRecord | None:
        api, ch_id = self._require_channel()
        if self._protocol_id != J2534_PROTOCOL_CAN:
            raise TransportError("recv_frame requires J2534 CAN protocol")
        if self._can_rx_queue:
            return self._can_rx_queue.popleft()
        timeout_val = max(0.0, float(timeout_s))
        deadline = time.monotonic() + timeout_val
        read_batch = getattr(api, "read_msgs_batch", None)
        if callable(read_batch):
            return self._recv_frame_batched(read_batch, ch_id, timeout_val, deadline)
        return self._recv_frame_single(api, ch_id, timeout_val, deadline)

    def send_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
        timeout_s: float = 0.1,
    ) -> None:
        api, ch_id = self._require_channel()
        if self.config.listen_only:
            raise TransportError("cannot transmit in listen-only mode")
        if self._protocol_id != J2534_PROTOCOL_CAN:
            raise TransportError("send_frame requires J2534 CAN protocol")
        if is_remote_frame:
            raise TransportError("J2534 CAN does not support remote frames")
        tx_flags = J2534_CAN_29BIT_ID if is_extended_id else 0
        raw = struct.pack(">I", int(can_id)) + bytes(data)
        msg = _make_passthru_msg(J2534_PROTOCOL_CAN, raw, tx_flags=tx_flags)
        num = ctypes.c_uint32(1)
        timeout_ms = max(1, round(float(timeout_s) * 1000.0))
        self._check(
            "PassThruWriteMsgs",
            api.PassThruWriteMsgs(ch_id, ctypes.byref(msg), ctypes.byref(num), timeout_ms),
        )

    def send_isotp(
        self,
        tx_id: int,
        payload: bytes,
        *,
        is_extended_id: bool = False,
        timeout_s: float = 1.0,
    ) -> None:
        api, ch_id = self._require_channel()
        if self.config.listen_only:
            raise TransportError("cannot transmit in listen-only mode")
        if self._protocol_id != J2534_PROTOCOL_ISO15765:
            raise TransportError("send_isotp requires J2534 ISO15765 protocol")
        tx_flags = J2534_ISO15765_FRAME_PAD | (J2534_CAN_29BIT_ID if is_extended_id else 0)
        raw = struct.pack(">I", int(tx_id)) + bytes(payload)
        msg = _make_passthru_msg(J2534_PROTOCOL_ISO15765, raw, tx_flags=tx_flags)
        num = ctypes.c_uint32(1)
        timeout_ms = max(1, round(float(timeout_s) * 1000.0))
        self._check(
            "PassThruWriteMsgs(ISO15765)",
            api.PassThruWriteMsgs(ch_id, ctypes.byref(msg), ctypes.byref(num), timeout_ms),
        )

    def _read_next_rx_msg(
        self,
        api: Any,  # noqa: ANN401
        ch_id: int,
        call_name: str,
        deadline: float,
    ) -> bytes | None:
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                return None
            msg = PASSTHRU_MSG()
            num = ctypes.c_uint32(1)
            status = api.PassThruReadMsgs(
                ch_id, ctypes.byref(msg), ctypes.byref(num), max(1, round(rem * 1000.0))
            )
            self._validate_read_status(call_name, status)
            if status == J2534_ERR_BUFFER_EMPTY or num.value == 0:
                if status == J2534_ERR_TIMEOUT:
                    return None
                rem_after = deadline - time.monotonic()
                if rem_after <= 0.0:
                    return None
                time.sleep(min(0.005, rem_after))
                continue
            if msg.RxStatus & J2534_RX_IGNORE_MASK:
                continue
            chunk = self._extract_kline_rx_bytes(msg)
            if chunk:
                return chunk

    def recv_isotp(self, rx_id: int, *, timeout_s: float = 1.0) -> bytes | None:
        api, ch_id = self._require_channel()
        if self._protocol_id != J2534_PROTOCOL_ISO15765:
            raise TransportError("recv_isotp requires J2534 ISO15765 protocol")
        deadline = time.monotonic() + max(0.001, float(timeout_s))
        while True:
            raw = self._read_next_rx_msg(api, ch_id, "PassThruReadMsgs(ISO15765)", deadline)
            if raw is None:
                return None
            if len(raw) > 4 and struct.unpack(">I", raw[:4])[0] == int(rx_id):
                return raw[4:]

    def write_bytes(self, data: bytes, *, strip_echo: bool = True) -> int:
        del strip_echo
        api, ch_id = self._require_channel()
        if self.config.listen_only:
            raise TransportError("cannot transmit in listen-only mode")
        if self._protocol_id not in (J2534_PROTOCOL_ISO9141, J2534_PROTOCOL_ISO14230):
            raise TransportError("write_bytes requires J2534 ISO9141 or ISO14230 protocol")
        raw = bytes(data)
        msg = _make_passthru_msg(self._protocol_id, raw)
        num = ctypes.c_uint32(1)
        self._check(
            "PassThruWriteMsgs(K-Line)",
            api.PassThruWriteMsgs(ch_id, ctypes.byref(msg), ctypes.byref(num), 1000),
        )
        return len(raw)

    def read_bytes(self, size: int, timeout_s: float = 0.2) -> bytes:
        api, ch_id = self._require_channel()
        if self._protocol_id not in (J2534_PROTOCOL_ISO9141, J2534_PROTOCOL_ISO14230):
            raise TransportError("read_bytes requires J2534 ISO9141 or ISO14230 protocol")
        want = max(0, int(size))
        if want == 0:
            return b""
        deadline = time.monotonic() + max(0.001, float(timeout_s))
        while len(self._kline_rx_buf) < want:
            chunk = self._read_next_rx_msg(api, ch_id, "PassThruReadMsgs(K-Line)", deadline)
            if chunk is None:
                break
            self._kline_rx_buf.extend(chunk)
        out = bytes(self._kline_rx_buf[:want])
        del self._kline_rx_buf[: len(out)]
        return out

    def read_kline_message(self, timeout_s: float = 0.5) -> bytes | None:
        """Read one complete ISO 9141 / ISO 14230 PassThru message, preserving frame boundaries."""
        api, ch_id = self._require_channel()
        if self._protocol_id not in (J2534_PROTOCOL_ISO9141, J2534_PROTOCOL_ISO14230):
            raise TransportError("read_kline_message requires J2534 ISO9141 or ISO14230 protocol")
        if self._kline_rx_buf:
            self._last_rx_checksum_present = None
            buffered = bytes(self._kline_rx_buf)
            self._kline_rx_buf.clear()
            return buffered
        deadline = time.monotonic() + max(0.001, float(timeout_s))
        return self._read_next_rx_msg(api, ch_id, "PassThruReadMsgs(K-Line)", deadline)

    def set_kline_timings(
        self,
        *,
        p1_max: int | None = None,
        p3_min: int | None = None,
        p4_min: int | None = None,
        loopback: int | None = None,
    ) -> None:
        """Configure optional ISO 9141 / ISO 14230 timing and loopback parameters via SET_CONFIG."""
        api, ch_id = self._require_channel()
        items: list[tuple[int, int]] = []
        if p1_max is not None:
            items.append((J2534_CFG_P1_MAX, int(p1_max)))
        if p3_min is not None:
            items.append((J2534_CFG_P3_MIN, int(p3_min)))
        if p4_min is not None:
            items.append((J2534_CFG_P4_MIN, int(p4_min)))
        if loopback is not None:
            items.append((J2534_CFG_LOOPBACK, int(loopback)))
        if not items:
            return
        arr = (SCONFIG * len(items))(*(SCONFIG(Parameter=p, Value=v) for p, v in items))
        cfg_list = SCONFIG_LIST(NumOfParams=len(items), ConfigPtr=arr)
        self._check(
            "PassThruIoctl(SET_CONFIG)",
            api.PassThruIoctl(ch_id, J2534_IOCTL_SET_CONFIG, ctypes.byref(cfg_list), None),
        )

    def set_baudrate(self, baudrate: int) -> None:
        api, ch_id = self._require_channel()
        cfg = SCONFIG(Parameter=J2534_CFG_DATA_RATE, Value=int(baudrate))
        cfg_list = SCONFIG_LIST(NumOfParams=1, ConfigPtr=ctypes.pointer(cfg))
        self._check(
            "PassThruIoctl(SET_CONFIG)",
            api.PassThruIoctl(ch_id, J2534_IOCTL_SET_CONFIG, ctypes.byref(cfg_list), None),
        )

    def five_baud_init(self, address: int) -> bytes:
        api, ch_id = self._require_channel()
        if self.config.listen_only:
            raise TransportError("cannot transmit in listen-only mode")
        if self._protocol_id not in (J2534_PROTOCOL_ISO9141, J2534_PROTOCOL_ISO14230):
            raise TransportError("five_baud_init requires J2534 ISO9141 or ISO14230 protocol")
        in_buf = (ctypes.c_ubyte * 1)(int(address) & 0xFF)
        out_buf = (ctypes.c_ubyte * 2)(0, 0)
        in_arr = SBYTE_ARRAY(NumOfBytes=1, BytePtr=in_buf)
        out_arr = SBYTE_ARRAY(NumOfBytes=2, BytePtr=out_buf)
        self._check(
            "PassThruIoctl(FIVE_BAUD_INIT)",
            api.PassThruIoctl(
                ch_id,
                J2534_IOCTL_FIVE_BAUD_INIT,
                ctypes.byref(in_arr),
                ctypes.byref(out_arr),
            ),
        )
        return bytes(out_buf[: min(2, int(out_arr.NumOfBytes))])

    def fast_init(self, request: bytes | None = None) -> bytes | None:
        api, ch_id = self._require_channel()
        if self.config.listen_only:
            raise TransportError("cannot transmit in listen-only mode")
        if self._protocol_id not in (J2534_PROTOCOL_ISO9141, J2534_PROTOCOL_ISO14230):
            raise TransportError("fast_init requires J2534 ISO9141 or ISO14230 protocol")
        payload = b"\x81\x10\xf1\x81" if request is None else bytes(request)
        tx = _make_passthru_msg(self._protocol_id, payload)
        rx = PASSTHRU_MSG()
        rx.ProtocolID = int(self._protocol_id)
        self._check(
            "PassThruIoctl(FAST_INIT)",
            api.PassThruIoctl(ch_id, J2534_IOCTL_FAST_INIT, ctypes.byref(tx), ctypes.byref(rx)),
        )
        if rx.DataSize > 0:
            return self._extract_kline_rx_bytes(rx)
        self._last_rx_checksum_present = None
        return b""


__all__ = ["J2534Connection"]
