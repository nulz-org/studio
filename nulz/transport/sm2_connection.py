"""Active Scanmatik 2 / 2 Pro connection implementation over ``nulz-sm2``.

Supports raw CAN / CAN-FD, native hardware ISO-TP (``j2534_hw_fc``), K-Line
(``ISO9141`` / ``ISO14230``), OBD pin multiplexing, internal 120-ohm CAN
termination on pins 6/14, non-intrusive OBD pin-16 ``VBATT`` readout, and
fail-closed programming voltage control.
"""

from __future__ import annotations

import contextlib
import time
from collections import deque
from typing import TYPE_CHECKING, Any, Literal

from nulz.model import DEFAULT_BITRATE, FrameRecord
from nulz.transport.base import TransportConfig, TransportConnection, TransportError
from nulz.transport.sm2_defs import (
    _KLINE_PROTOCOLS,
    SM2_CAN_RX_QUEUE_MAXLEN,
    SM2_DEFAULT_KLINE_BAUDRATE,
    SM2_TIMESTAMP_SOURCE,
    _build_hw_can_filters,
    _build_sm2_tx_frame,
    _is_sm2_timeout,
    _is_sm2_transient_exception,
    _load_sm2,
    _parse_int_option,
    _require_sm2,
    _resolve_sm2_protocol,
    _sm2_frames_to_records,
    _translate_sm2_error,
    parse_sm2_can_pins,
    parse_sm2_channel,
    parse_sm2_kline_pins,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence


class Sm2Connection(TransportConnection):
    """Active Scanmatik 2 / 2 Pro connection over ``nulz-sm2``."""

    supports_non_intrusive_vbatt: bool = True
    has_hardware_timestamps: bool = False
    timestamp_source: str = SM2_TIMESTAMP_SOURCE

    def __init__(
        self,
        config: TransportConfig,
        *,
        device: Any = None,  # noqa: ANN401
        device_factory: Callable[[dict[str, Any]], Any] | None = None,
    ) -> None:
        super().__init__(config)
        self._injected_device = device
        self._device_factory = device_factory
        self._owns_device = device is None
        self._device: Any = None
        self._protocol: str = "can"
        self._bus_idx: int = 0
        self._can_pins: tuple[int, int] = (6, 14)
        self._termination_120_ohm: bool = False
        self._fd_data_bitrate: int = 0
        self._can_bitrate: int = DEFAULT_BITRATE
        self._can_rx_queue: deque[FrameRecord] = deque(maxlen=SM2_CAN_RX_QUEUE_MAXLEN)
        self._can_stream: Any = None
        self._last_batch_mono: float | None = None
        self._last_emitted_mono: float | None = None
        self._isotp_channel: Any = None
        self._isotp_active_pair: tuple[int, int, bool] | None = None
        self._isotp_mode: str = "j2534_hw_fc"
        self._kline_channel: Any = None
        self._kline_rx_buf = bytearray()
        self._kline_baudrate: int = SM2_DEFAULT_KLINE_BAUDRATE
        self._kline_pins: tuple[int, int, bool] = (7, 15, False)
        self._kline_timings: tuple[int, int, int] = (20, 55, 5)
        self._kline_parity: Literal["none", "odd", "even"] = "none"
        self._kline_no_checksum: bool = False
        self._vprog_used: bool = False
        self._channel_configured: bool = False

    @property
    def protocol(self) -> str:
        return self._protocol

    @property
    def bus_idx(self) -> int:
        return self._bus_idx

    @property
    def isotp_mode(self) -> str:
        return self._isotp_mode

    @property
    def prefers_atomic_isotp_request(self) -> bool:
        """Return True when the active ISO-TP mode only supports atomic ``request_isotp()``."""
        return self._protocol == "iso15765" and self._isotp_mode == "sync_0b"

    @property
    def hardware_isotp_max_pdu_size(self) -> int | None:
        """Return max hardware ISO-TP PDU size in bytes when open in ISO15765 mode."""
        return 4095 if self._protocol == "iso15765" else None

    @property
    def has_hardware_checksum(self) -> bool:
        """Return True when SM2 K-Line automatically appends/verifies ISO checksums."""
        return self._protocol in _KLINE_PROTOCOLS and not self._kline_no_checksum

    def is_transient_error(self, error: Exception) -> bool:
        """Treat single USB/bus timeouts and recovered USB I/O glitches as recoverable."""
        if _is_sm2_transient_exception(error):
            return True
        cause = getattr(error, "__cause__", None)
        return isinstance(cause, Exception) and _is_sm2_transient_exception(cause)

    @property
    def can_stream_stats(self) -> Any:  # noqa: ANN401
        """Return live ``Sm2CanStreamStats`` when background CAN streaming is active."""
        stream = self._can_stream
        return stream.stats() if stream is not None and hasattr(stream, "stats") else None

    def _start_can_stream(self, dev: Any) -> None:  # noqa: ANN401
        self._stop_can_stream()
        open_stream = getattr(dev, "open_can_stream", None)
        if callable(open_stream):
            self._can_stream = open_stream(self._bus_idx)

    def _stop_can_stream(self) -> None:
        stream = self._can_stream
        self._can_stream = None
        if stream is not None:
            with contextlib.suppress(Exception):
                stream.close()

    def _require_device(self) -> Any:  # noqa: ANN401
        if not self._open or self._device is None:
            raise TransportError("SM2 connection is not open")
        return self._device

    def _open_device(self) -> Any:  # noqa: ANN401
        if self._injected_device is not None:
            self._owns_device = False
            return self._injected_device
        open_kwargs = parse_sm2_channel(self.config.channel)
        if self._device_factory is not None:
            self._owns_device = True
            return self._device_factory(open_kwargs)
        sm2 = _require_sm2()
        self._owns_device = True
        return sm2.Sm2Device.open(**open_kwargs)

    def _open_can_mode(self, dev: Any) -> None:  # noqa: ANN401
        raw_br = int(self.config.bitrate or 0)
        self._can_bitrate = raw_br if raw_br > 0 else DEFAULT_BITRATE
        self._fd_data_bitrate = max(
            0,
            _parse_int_option(
                self.config.option("fd_data_bitrate", self.config.option("data_bitrate", 0)),
                0,
            ),
        )
        hw_filters = _build_hw_can_filters(self.config.option("can_filters"))
        self._bus_idx = int(
            dev.configure_can(
                bitrate=self._can_bitrate,
                pins=self._can_pins,
                fd_data_bitrate=self._fd_data_bitrate,
                listen_only=bool(self.config.listen_only),
                termination_120_ohm=self._termination_120_ohm,
                filters=hw_filters,
            )
        )
        self._last_batch_mono = None
        self._last_emitted_mono = None
        self._start_can_stream(dev)

    def _open_isotp_channel(
        self,
        dev: Any,  # noqa: ANN401
        tx_id: int,
        rx_id: int,
        *,
        is_extended_id: bool = False,
        mode: str | None = None,
    ) -> Any:  # noqa: ANN401
        pad_frame = bool(self.config.option("pad_frame", default=True))
        pad_byte = _parse_int_option(self.config.option("pad_byte", 0x00), 0x00) & 0xFF
        raw_mode = self._isotp_mode if mode is None else mode
        isotp_mode = str(raw_mode or "j2534_hw_fc").strip().lower()
        if isotp_mode not in ("j2534_hw_fc", "sync_0b"):
            raise TransportError(f"unsupported SM2 isotp_mode: {isotp_mode!r}")
        default_isotp_ms = 5000 if isotp_mode == "sync_0b" else 1000
        n_bs_ms = _parse_int_option(
            self.config.option("n_bs_ms", default_isotp_ms), default_isotp_ms
        )
        n_cr_ms = _parse_int_option(
            self.config.option("n_cr_ms", default_isotp_ms), default_isotp_ms
        )
        ch = dev.open_isotp(
            tx_id=int(tx_id),
            rx_id=int(rx_id),
            bitrate=self._can_bitrate,
            pins=self._can_pins,
            is_extended_id=bool(is_extended_id),
            pad_frame=pad_frame,
            pad_byte=pad_byte,
            termination_120_ohm=self._termination_120_ohm,
            mode=isotp_mode,
            n_bs_ms=n_bs_ms,
            n_cr_ms=n_cr_ms,
        )
        self._isotp_channel = ch
        self._isotp_mode = isotp_mode
        self._bus_idx = int(getattr(ch, "bus_idx", self._bus_idx))
        self._isotp_active_pair = (int(tx_id), int(rx_id), bool(is_extended_id))
        return ch

    def _reconfigure_kline(self, dev: Any) -> Any:  # noqa: ANN401
        k_pin, l_pin, k_only = self._kline_pins
        p1_max, p3_min, p4_min = self._kline_timings
        ch = dev.configure_kline(
            baudrate=self._kline_baudrate,
            k_pin=k_pin,
            l_pin=l_pin,
            k_line_only=k_only,
            p1_max_ms=p1_max,
            p3_min_ms=p3_min,
            p4_min_ms=p4_min,
            parity=self._kline_parity,
            allow_p3_less_than_p1=p3_min < p1_max,
            no_checksum=self._kline_no_checksum,
        )
        self._kline_channel = ch
        self._kline_rx_buf.clear()
        return ch

    def _open_kline_mode(self, dev: Any) -> None:  # noqa: ANN401
        raw_baud = int(self.config.bitrate or 0)
        self._kline_baudrate = (
            SM2_DEFAULT_KLINE_BAUDRATE if raw_baud <= 0 or raw_baud == DEFAULT_BITRATE else raw_baud
        )
        self._kline_pins = parse_sm2_kline_pins(self.config.options)
        self._kline_timings = (
            _parse_int_option(self.config.option("p1_max_ms", 20), 20),
            _parse_int_option(self.config.option("p3_min_ms", 55), 55),
            _parse_int_option(self.config.option("p4_min_ms", 5), 5),
        )
        parity_raw = str(self.config.option("parity", "none") or "none").strip().lower()
        if parity_raw == "none":
            self._kline_parity = "none"
        elif parity_raw == "odd":
            self._kline_parity = "odd"
        elif parity_raw == "even":
            self._kline_parity = "even"
        else:
            raise TransportError(f"unsupported SM2 K-Line parity: {parity_raw!r}")
        self._kline_no_checksum = bool(self.config.option("no_checksum", default=False))
        self._reconfigure_kline(dev)

    def open(self) -> None:
        if self._open:
            return
        self._protocol = _resolve_sm2_protocol(self.config.interface, self.config.protocol)
        if self._protocol == "iso15765" and self.config.listen_only:
            raise TransportError(
                "SM2 ISO15765 cannot open in listen-only mode "
                "(hardware installs TX Flow Control filter)"
            )
        if self._protocol in ("can", "iso15765"):
            self._can_pins = parse_sm2_can_pins(self.config.option("can_pins"))
            self._termination_120_ohm = bool(
                self.config.option("termination_120_ohm", default=False)
            )
            if self._termination_120_ohm and self._can_pins != (6, 14):
                raise TransportError("SM2 120-ohm termination is only available on CAN pins 6/14")
        else:
            self._can_pins = (6, 14)
            self._termination_120_ohm = False
        try:
            dev = self._open_device()
            self._device = dev
            if self._protocol == "can":
                self._open_can_mode(dev)
                self._channel_configured = True
            elif self._protocol == "iso15765":
                raw_br = int(self.config.bitrate or 0)
                self._can_bitrate = raw_br if raw_br > 0 else DEFAULT_BITRATE
                tx_id = _parse_int_option(self.config.option("isotp_tx_id", 0x7E0), 0x7E0)
                rx_id = _parse_int_option(self.config.option("isotp_rx_id", 0x7E8), 0x7E8)
                is_ext = (
                    bool(self.config.option("extended_id", default=False))
                    or tx_id > 0x7FF
                    or rx_id > 0x7FF
                )
                init_mode = str(self.config.option("isotp_mode", "j2534_hw_fc") or "j2534_hw_fc")
                self._open_isotp_channel(dev, tx_id, rx_id, is_extended_id=is_ext, mode=init_mode)
                self._channel_configured = True
            else:
                self._open_kline_mode(dev)
                self._channel_configured = True
            self._open = True
        except Exception as exc:
            self.close()
            raise _translate_sm2_error(exc, isotp=(self._protocol == "iso15765")) from exc

    def close(self) -> None:
        self._stop_can_stream()
        dev = self._device
        owns = self._owns_device
        was_vprog = self._vprog_used
        was_term = self._termination_120_ohm
        was_configured = self._channel_configured
        proto = self._protocol
        bus_idx = self._bus_idx
        self._device = None
        self._isotp_channel = None
        self._isotp_active_pair = None
        self._isotp_mode = "j2534_hw_fc"
        self._kline_channel = None
        self._can_rx_queue.clear()
        self._last_batch_mono = None
        self._last_emitted_mono = None
        self._kline_rx_buf.clear()
        self._vprog_used = False
        self._termination_120_ohm = False
        self._channel_configured = False
        self._open = False
        if dev is None:
            return
        if was_vprog:
            with contextlib.suppress(Exception):
                dev.disable_programming_voltage()
        if owns:
            with contextlib.suppress(Exception):
                dev.close()
        elif was_configured and proto in ("can", "iso15765"):
            if was_term:
                with contextlib.suppress(Exception):
                    dev.set_can_termination(enabled=False)
            with contextlib.suppress(Exception):
                dev.disable_can(bus_idx)
        elif was_configured and proto in _KLINE_PROTOCOLS:
            with contextlib.suppress(Exception):
                dev.disable_kline()

    def flush(self) -> None:
        self._can_rx_queue.clear()
        self._last_batch_mono = None
        self._kline_rx_buf.clear()
        if self._can_stream is not None:
            with contextlib.suppress(Exception):
                self._can_stream.flush()
            return
        dev = self._device
        if dev is None:
            return
        if self._isotp_channel is not None:
            with contextlib.suppress(Exception):
                self._isotp_channel.flush()
            return
        if self._kline_channel is not None:
            with contextlib.suppress(Exception):
                self._kline_channel.flush()
            return
        sm2 = _load_sm2()
        if sm2 is not None:
            mask = (
                sm2.FifoClearMask.CAN0_RX,
                sm2.FifoClearMask.CAN1_RX,
                sm2.FifoClearMask.CAN2_RX,
            )[self._bus_idx % 3]
            with contextlib.suppress(Exception):
                dev.clear_fifos(mask)

    # -- CAN / CAN-FD operations -----------------------------------------------

    def set_can_filters(self, filters: Sequence[Any] | None) -> None:
        """Apply hardware acceptance filters on an active raw CAN connection."""
        dev = self._require_device()
        if self._protocol != "can":
            raise TransportError("set_can_filters requires SM2 CAN protocol")
        hw_filters = _build_hw_can_filters(filters)
        self._stop_can_stream()
        try:
            self._bus_idx = int(
                dev.configure_can(
                    bitrate=self._can_bitrate,
                    pins=self._can_pins,
                    fd_data_bitrate=self._fd_data_bitrate,
                    listen_only=bool(self.config.listen_only),
                    termination_120_ohm=self._termination_120_ohm,
                    filters=hw_filters,
                )
            )
            self._can_rx_queue.clear()
            self._last_batch_mono = None
            self._start_can_stream(dev)
        except Exception as exc:
            raise _translate_sm2_error(exc) from exc

    def _enqueue_sm2_frames(self, frames: Sequence[Any]) -> None:
        records, batch_mono, emitted_mono = _sm2_frames_to_records(
            frames,
            prev_poll_mono=self._last_batch_mono,
            last_emitted_mono=self._last_emitted_mono,
            now_mono=time.monotonic(),
            bitrate=self._can_bitrate,
        )
        if not records:
            return
        self._last_batch_mono = batch_mono
        self._last_emitted_mono = emitted_mono
        self._can_rx_queue.extend(records)

    def _recv_frame_legacy(self, dev: Any, timeout_val: float) -> FrameRecord | None:  # noqa: ANN401
        deadline = time.monotonic() + timeout_val
        while True:
            rem = 0.0 if timeout_val == 0.0 else max(0.0, deadline - time.monotonic())
            try:
                polled = dev.recv_can_frames(self._bus_idx, max_frames=256, timeout_s=rem)
            except Exception as exc:
                raise _translate_sm2_error(exc) from exc
            if polled:
                self._enqueue_sm2_frames(polled)
                if self._can_rx_queue:
                    return self._can_rx_queue.popleft()
            else:
                self._last_batch_mono = time.monotonic()
            if timeout_val == 0.0 or time.monotonic() >= deadline or not polled:
                return None

    def recv_frame(self, timeout_s: float = 0.1) -> FrameRecord | None:
        dev = self._require_device()
        if self._protocol != "can":
            raise NotImplementedError(f"recv_frame is not supported in SM2 {self._protocol!r} mode")
        if self._can_rx_queue:
            return self._can_rx_queue.popleft()
        timeout_val = max(0.0, float(timeout_s))
        stream = self._can_stream
        if stream is None:
            return self._recv_frame_legacy(dev, timeout_val)
        try:
            polled = stream.recv_batch(max_frames=256, timeout_s=timeout_val)
        except Exception as exc:
            raise _translate_sm2_error(exc) from exc
        if polled:
            self._enqueue_sm2_frames(polled)
            if self._can_rx_queue:
                return self._can_rx_queue.popleft()
        return None

    def send_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
        timeout_s: float = 0.1,
    ) -> None:
        dev = self._require_device()
        if self.config.listen_only:
            raise TransportError("cannot transmit in listen-only mode")
        if self._protocol != "can":
            raise TransportError("send_frame requires SM2 CAN protocol")
        frame = _build_sm2_tx_frame(
            can_id,
            data,
            is_extended_id=is_extended_id,
            is_remote_frame=is_remote_frame,
            fd_data_bitrate=self._fd_data_bitrate,
            bus_idx=self._bus_idx,
        )
        stream = self._can_stream
        try:
            if stream is not None:
                stream.send([frame], timeout_s=max(0.5, float(timeout_s)))
                return
            rx = dev.send_can_frames(
                self._bus_idx,
                [frame],
                timeout_s=max(0.5, float(timeout_s)),
            )
        except Exception as exc:
            raise _translate_sm2_error(exc) from exc
        if rx:
            self._enqueue_sm2_frames(rx)

    # -- Native hardware ISO-TP (j2534_hw_fc) ----------------------------------

    def ensure_isotp_flow_control_filter(
        self,
        tx_id: int,
        rx_id: int,
        *,
        is_extended_id: bool = False,
    ) -> None:
        """Ensure hardware ISO-TP Flow Control filter is configured for ``(tx_id, rx_id)``."""
        dev = self._require_device()
        if self.config.listen_only:
            raise TransportError("cannot install ISO-TP flow-control filter in listen-only mode")
        if self._protocol != "iso15765":
            raise TransportError("ensure_isotp_flow_control_filter requires SM2 ISO15765 protocol")
        pair = (
            int(tx_id),
            int(rx_id),
            bool(is_extended_id) or int(tx_id) > 0x7FF or int(rx_id) > 0x7FF,
        )
        if self._isotp_active_pair == pair and self._isotp_channel is not None:
            return
        try:
            self._open_isotp_channel(dev, pair[0], pair[1], is_extended_id=pair[2])
        except Exception as exc:
            raise _translate_sm2_error(exc, isotp=True) from exc

    def set_isotp_mode(self, mode: str) -> None:
        """Switch active SM2 ISO15765 channel between ``j2534_hw_fc`` and ``sync_0b``."""
        dev = self._require_device()
        if self._protocol != "iso15765" or self._isotp_active_pair is None:
            raise TransportError("set_isotp_mode requires SM2 ISO15765 protocol")
        norm = str(mode or "").strip().lower()
        if norm not in ("j2534_hw_fc", "sync_0b"):
            raise TransportError(f"unsupported SM2 isotp_mode: {mode!r}")
        if norm == self._isotp_mode and self._isotp_channel is not None:
            return
        tx_id, rx_id, is_ext = self._isotp_active_pair
        try:
            ch = self._open_isotp_channel(dev, tx_id, rx_id, is_extended_id=is_ext, mode=norm)
        except Exception as exc:
            raise _translate_sm2_error(exc, isotp=True) from exc
        with contextlib.suppress(Exception):
            ch.flush()

    @contextlib.contextmanager
    def bulk_isotp_session(self) -> Generator[None]:
        """Temporarily switch CAN0 ISO15765 to ``sync_0b`` for NRC-0x78-free bulk transfers."""
        prev_mode = self._isotp_mode
        switched = False
        if (
            self._open
            and self._protocol == "iso15765"
            and self._bus_idx == 0
            and prev_mode != "sync_0b"
        ):
            try:
                self.set_isotp_mode("sync_0b")
                switched = True
            except Exception:  # noqa: BLE001
                switched = False
        try:
            yield
        finally:
            if switched:
                with contextlib.suppress(Exception):
                    self.set_isotp_mode(prev_mode)

    def _require_isotp_channel(self) -> Any:  # noqa: ANN401
        self._require_device()
        if self._protocol != "iso15765" or self._isotp_channel is None:
            raise TransportError("SM2 connection is not open in ISO15765 mode")
        return self._isotp_channel

    def send_isotp(
        self,
        tx_id: int,
        payload: bytes,
        *,
        is_extended_id: bool = False,
        timeout_s: float = 1.0,
    ) -> None:
        if self.config.listen_only:
            raise TransportError("cannot transmit in listen-only mode")
        ch = self._require_isotp_channel()
        cur_pair = self._isotp_active_pair
        if cur_pair is not None and (
            cur_pair[0] != int(tx_id) or cur_pair[2] != bool(is_extended_id)
        ):
            self.ensure_isotp_flow_control_filter(
                int(tx_id), cur_pair[1], is_extended_id=bool(is_extended_id)
            )
            ch = self._require_isotp_channel()
        try:
            ch.send_pdu(bytes(payload), timeout_s=max(0.05, float(timeout_s)))
        except Exception as exc:
            raise _translate_sm2_error(exc, isotp=True) from exc

    def recv_isotp(self, rx_id: int, *, timeout_s: float = 1.0) -> bytes | None:
        ch = self._require_isotp_channel()
        cur_pair = self._isotp_active_pair
        if cur_pair is not None and cur_pair[1] != int(rx_id):
            self.ensure_isotp_flow_control_filter(
                cur_pair[0], int(rx_id), is_extended_id=cur_pair[2]
            )
            ch = self._require_isotp_channel()
        try:
            return bytes(ch.recv_pdu(timeout_s=max(0.0, float(timeout_s))))
        except Exception as exc:
            if _is_sm2_timeout(exc):
                return None
            raise _translate_sm2_error(exc, isotp=True) from exc

    def request_isotp(
        self,
        tx_id: int,
        rx_id: int,
        payload: bytes,
        *,
        is_extended_id: bool = False,
        timeout_s: float = 2.0,
    ) -> bytes:
        """Execute a hardware ISO-TP exchange (atomic in ``sync_0b``; NRC 0x78 in hw FC)."""
        if self.config.listen_only:
            raise TransportError("cannot transmit in listen-only mode")
        self.ensure_isotp_flow_control_filter(tx_id, rx_id, is_extended_id=is_extended_id)
        ch = self._require_isotp_channel()
        try:
            return bytes(ch.request(bytes(payload), timeout_s=max(0.05, float(timeout_s))))
        except Exception as exc:
            raise _translate_sm2_error(exc, isotp=True) from exc

    # -- K-Line (ISO9141 / ISO14230) -------------------------------------------

    def _require_kline_channel(self) -> Any:  # noqa: ANN401
        self._require_device()
        if self._protocol not in _KLINE_PROTOCOLS or self._kline_channel is None:
            raise TransportError("SM2 connection is not open in K-Line protocol mode")
        return self._kline_channel

    def write_bytes(self, data: bytes, *, strip_echo: bool = True) -> int:
        del strip_echo
        if self.config.listen_only:
            raise TransportError("cannot transmit in listen-only mode")
        ch = self._require_kline_channel()
        raw = bytes(data)
        try:
            ch.send(raw)
        except Exception as exc:
            raise _translate_sm2_error(exc) from exc
        return len(raw)

    def read_bytes(self, size: int, timeout_s: float = 0.2) -> bytes:
        ch = self._require_kline_channel()
        want = max(0, int(size))
        if want == 0:
            return b""
        deadline = time.monotonic() + max(0.001, float(timeout_s))
        while len(self._kline_rx_buf) < want:
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                break
            try:
                msg = ch.recv(timeout_s=rem)
            except Exception as exc:
                if _is_sm2_timeout(exc):
                    break
                raise _translate_sm2_error(exc) from exc
            if msg:
                self._kline_rx_buf.extend(bytes(msg))
        out = bytes(self._kline_rx_buf[:want])
        del self._kline_rx_buf[: len(out)]
        return out

    def read_kline_message(self, timeout_s: float = 0.5) -> bytes | None:
        """Read one complete K-Line message preserving frame boundaries."""
        ch = self._require_kline_channel()
        if self._kline_rx_buf:
            buffered = bytes(self._kline_rx_buf)
            self._kline_rx_buf.clear()
            return buffered
        try:
            return bytes(ch.recv(timeout_s=max(0.001, float(timeout_s))))
        except Exception as exc:
            if _is_sm2_timeout(exc):
                return None
            raise _translate_sm2_error(exc) from exc

    def set_baudrate(self, baudrate: int) -> None:
        dev = self._require_device()
        if self._protocol not in _KLINE_PROTOCOLS:
            raise TransportError("set_baudrate requires SM2 K-Line protocol")
        prev_baud = self._kline_baudrate
        self._kline_baudrate = int(baudrate)
        try:
            self._reconfigure_kline(dev)
        except Exception as exc:
            self._kline_baudrate = prev_baud
            raise _translate_sm2_error(exc) from exc

    @staticmethod
    def _j2534_half_ms_to_ms(value: int) -> int:
        ticks = max(0, int(value))
        return 0 if ticks == 0 else (ticks + 1) // 2

    def set_kline_timings(
        self,
        *,
        p1_max: int | None = None,
        p3_min: int | None = None,
        p4_min: int | None = None,
        loopback: int | None = None,
    ) -> None:
        """Update SM2 SUART P1_MAX / P3_MIN / P4_MIN timings (J2534 0.5 ms units)."""
        del loopback
        dev = self._require_device()
        if self._protocol not in _KLINE_PROTOCOLS:
            raise TransportError("set_kline_timings requires SM2 K-Line protocol")
        if p1_max is None and p3_min is None and p4_min is None:
            return
        prev_timings = self._kline_timings
        cur_p1, cur_p3, cur_p4 = prev_timings
        self._kline_timings = (
            cur_p1 if p1_max is None else self._j2534_half_ms_to_ms(p1_max),
            cur_p3 if p3_min is None else self._j2534_half_ms_to_ms(p3_min),
            cur_p4 if p4_min is None else self._j2534_half_ms_to_ms(p4_min),
        )
        try:
            self._reconfigure_kline(dev)
        except Exception as exc:
            self._kline_timings = prev_timings
            raise _translate_sm2_error(exc) from exc

    def fast_init(self, request: bytes | None = None) -> bytes | None:
        if self.config.listen_only:
            raise TransportError("cannot transmit in listen-only mode")
        ch = self._require_kline_channel()
        payload = b"\x81\x10\xf1\x81" if request is None else bytes(request)
        try:
            return bytes(ch.fast_init(payload))
        except Exception as exc:
            raise _translate_sm2_error(exc) from exc

    def five_baud_init(self, address: int) -> bytes:
        if self.config.listen_only:
            raise TransportError("cannot transmit in listen-only mode")
        ch = self._require_kline_channel()
        kwargs: dict[str, Any] = {}
        sm2 = _load_sm2()
        if sm2 is not None:
            kwargs["flags"] = (
                sm2.FiveBaudFlags.NONE
                if self._protocol == "iso14230"
                else sm2.FiveBaudFlags.ISO9141
            )
        try:
            result = ch.five_baud_init(int(address) & 0xFF, **kwargs)
        except Exception as exc:
            raise _translate_sm2_error(exc) from exc
        keywords = getattr(result, "keywords", None)
        if keywords is not None:
            return bytes(keywords)
        return bytes(result)

    # -- Battery voltage & fail-closed programming voltage ---------------------

    def read_battery_voltage(self) -> float:
        """Read OBD pin 16 battery voltage in Volts via SM2 ``0x20`` (``READ_VBATT``)."""
        dev = self._require_device()
        try:
            return float(dev.read_vbatt())
        except Exception as exc:
            raise _translate_sm2_error(exc) from exc

    def read_prog_voltage(self) -> float:
        """Read measured Vprog output voltage in Volts via SM2 ``0x20``."""
        dev = self._require_device()
        try:
            return float(dev.read_prog_voltage())
        except Exception as exc:
            raise _translate_sm2_error(exc) from exc

    def set_programming_voltage(self, pin: int, voltage_mv: int) -> None:
        """Apply fail-closed Vprog (5000..24000 mV, SHORT_TO_GROUND, or VOLTAGE_OFF)."""
        dev = self._require_device()
        if self.config.listen_only:
            raise TransportError("cannot control programming voltage in listen-only mode")
        self._vprog_used = True
        try:
            dev.set_programming_voltage(int(pin), int(voltage_mv))
        except Exception as exc:
            raise _translate_sm2_error(exc) from exc

    def disable_programming_voltage(self, pin: int | None = None) -> None:
        """Disable programming voltage on ``pin`` (or all pins when ``pin is None``)."""
        dev = self._require_device()
        try:
            dev.disable_programming_voltage(None if pin is None else int(pin))
        except Exception as exc:
            raise _translate_sm2_error(exc) from exc
        if pin is None:
            self._vprog_used = False


__all__ = ["Sm2Connection"]
