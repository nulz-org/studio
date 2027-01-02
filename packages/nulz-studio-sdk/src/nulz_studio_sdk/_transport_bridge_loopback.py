"""In-memory loopback TransportConnection/TransportProvider for bridge CLI smoke testing."""

from __future__ import annotations

import contextlib
import threading
import time
from collections import deque
from typing import TYPE_CHECKING

from nulz_studio_sdk.records import DEFAULT_BITRATE, FrameRecord
from nulz_studio_sdk.transport import (
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportError,
    TransportProvider,
)

if TYPE_CHECKING:
    from collections.abc import Generator


class LoopbackTransportConnection(TransportConnection):
    """In-memory loopback ``TransportConnection`` for CLI smoke and contract testing."""

    supports_non_intrusive_vbatt: bool = True

    def __init__(self, config: TransportConfig) -> None:
        super().__init__(config)
        self._lock = threading.RLock()
        self._can_rx: deque[FrameRecord] = deque()
        self._isotp_rx: deque[bytes] = deque()
        self._kline_rx = bytearray()
        self._baudrate: int = int(config.bitrate or 4800)
        self._bulk_active: bool = False
        self._bulk_enters: int = 0
        self._bulk_exits: int = 0
        self._vprog_pins: dict[int, int] = {}

    @property
    def hardware_isotp_max_pdu_size(self) -> int | None:
        proto = (self.config.protocol or "").strip().lower()
        iface = (self.config.interface or "").strip().lower()
        return 4095 if proto == "iso15765" or iface == "iso15765" else None

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        with self._lock:
            self._can_rx.clear()
            self._isotp_rx.clear()
            self._kline_rx.clear()
            self._vprog_pins.clear()
            self._bulk_active = False
            self._open = False

    def flush(self) -> None:
        with self._lock:
            self._can_rx.clear()
            self._isotp_rx.clear()
            self._kline_rx.clear()

    def send_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
        timeout_s: float = 0.1,
    ) -> None:
        del timeout_s
        if not self._open:
            raise TransportError("loopback transport is not open")
        with self._lock:
            now = time.monotonic()
            self._can_rx.append(
                FrameRecord(
                    arbitration_id=int(can_id),
                    data=bytes(data),
                    timestamp=now,
                    received_monotonic=now,
                    is_extended_id=bool(is_extended_id),
                    is_remote_frame=bool(is_remote_frame),
                )
            )

    def recv_frame(self, timeout_s: float = 0.1) -> FrameRecord | None:
        del timeout_s
        if not self._open:
            raise TransportError("loopback transport is not open")
        with self._lock:
            return self._can_rx.popleft() if self._can_rx else None

    def send_isotp(
        self,
        tx_id: int,
        payload: bytes,
        *,
        is_extended_id: bool = False,
        timeout_s: float = 1.0,
    ) -> None:
        del tx_id, is_extended_id, timeout_s
        if not self._open:
            raise TransportError("loopback transport is not open")
        with self._lock:
            self._isotp_rx.append(bytes(payload))

    def recv_isotp(self, rx_id: int, *, timeout_s: float = 1.0) -> bytes | None:
        del rx_id, timeout_s
        if not self._open:
            raise TransportError("loopback transport is not open")
        with self._lock:
            return self._isotp_rx.popleft() if self._isotp_rx else None

    @contextlib.contextmanager
    def bulk_isotp_session(self) -> Generator[None]:
        with self._lock:
            self._bulk_active = True
            self._bulk_enters += 1
        try:
            yield
        finally:
            with self._lock:
                self._bulk_active = False
                self._bulk_exits += 1

    def write_bytes(self, data: bytes, *, strip_echo: bool = True) -> int:
        del strip_echo
        if not self._open:
            raise TransportError("loopback transport is not open")
        raw = bytes(data)
        with self._lock:
            self._kline_rx.extend(raw)
        return len(raw)

    def read_bytes(self, size: int, timeout_s: float = 0.2) -> bytes:
        del timeout_s
        if not self._open:
            raise TransportError("loopback transport is not open")
        want = max(0, int(size))
        with self._lock:
            out = bytes(self._kline_rx[:want])
            del self._kline_rx[: len(out)]
            return out

    def set_baudrate(self, baudrate: int) -> None:
        if not self._open:
            raise TransportError("loopback transport is not open")
        with self._lock:
            self._baudrate = int(baudrate)

    def fast_init(self, request: bytes | None = None) -> bytes | None:
        if not self._open:
            raise TransportError("loopback transport is not open")
        return b"\xc1\xe9\x8f" if request is not None else None

    def five_baud_init(self, address: int) -> bytes:
        del address
        if not self._open:
            raise TransportError("loopback transport is not open")
        return b"\xe9\x8f"

    def read_battery_voltage(self) -> float | None:
        if not self._open:
            raise TransportError("loopback transport is not open")
        raw = self.config.option("vbatt", 12.6)
        return None if raw is None else float(raw)

    def set_programming_voltage(self, pin: int, voltage_mv: int) -> None:
        if not self._open:
            raise TransportError("loopback transport is not open")
        with self._lock:
            self._vprog_pins[int(pin)] = int(voltage_mv)

    def disable_programming_voltage(self, pin: int | None = None) -> None:
        if not self._open:
            raise TransportError("loopback transport is not open")
        with self._lock:
            if pin is None:
                self._vprog_pins.clear()
            else:
                self._vprog_pins.pop(int(pin), None)


class LoopbackTransportProvider(TransportProvider):
    """Built-in in-memory loopback provider for standalone CLI bridge verification."""

    provider_id: str = "loopback"
    display_name: str = "Loopback (In-Memory Bridge Test Adapter)"
    kind = "can"
    capabilities = TransportCapabilities(
        can_frames=True,
        raw_tx=True,
        listen_only=False,
        isotp_native=True,
        kline_bytes=True,
    )

    def supported_interfaces(self) -> tuple[str, ...]:
        return ("can", "iso15765", "kline")

    def open(self, config: TransportConfig) -> LoopbackTransportConnection:
        iface = (config.interface or "can").strip().lower()
        proto = (config.protocol or iface or "can").strip().lower()
        normalized = TransportConfig(
            provider_id=self.provider_id,
            interface=iface,
            channel=config.channel or "loopback0",
            bitrate=int(config.bitrate or DEFAULT_BITRATE),
            listen_only=bool(config.listen_only),
            protocol=proto,
            options=dict(config.options),
        )
        conn = LoopbackTransportConnection(normalized)
        conn.open()
        return conn


__all__ = [
    "LoopbackTransportConnection",
    "LoopbackTransportProvider",
]
