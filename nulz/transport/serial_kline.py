"""Serial / K-Line TransportProvider for FTDI / VAG-COM KKL adapters (SSM, ISO 9141-2, KWP2000)."""

from __future__ import annotations

import contextlib
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz.model import DEFAULT_BITRATE
from nulz.transport.base import (
    DiscoveredDevice,
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportError,
    TransportOptionSpec,
    TransportProvider,
)

if TYPE_CHECKING:
    from collections.abc import Callable

DEFAULT_KLINE_BAUDRATE = 4800  # Subaru SSM default; ISO 9141-2 / KWP2000 uses 10400.
ISO9141_BAUDRATE = 10_400


_SERIAL_PARITY_MAP: dict[str, str] = {
    "none": "N",
    "n": "N",
    "odd": "O",
    "o": "O",
    "even": "E",
    "e": "E",
}


def _parse_serial_parity(raw: object) -> str:
    key = str(raw or "none").strip().lower()
    if key in _SERIAL_PARITY_MAP:
        return _SERIAL_PARITY_MAP[key]
    raise TransportError(f"unsupported serial K-Line parity: {raw!r} (expected none, odd, even)")


def _open_pyserial(port: str, baudrate: int, timeout: float, *, parity: str = "N") -> Any:  # noqa: ANN401
    try:
        import serial  # noqa: PLC0415  # ty: ignore[import-not-found]
    except ImportError as exc:
        raise TransportError(
            "pyserial is not installed; install pyserial for Serial/K-Line adapters"
        ) from exc
    return serial.Serial(
        port=port,
        baudrate=int(baudrate),
        bytesize=8,
        parity=parity,
        stopbits=1,
        timeout=float(timeout),
        write_timeout=max(0.5, float(timeout)),
    )


def _default_serial_factory(port: str, baudrate: int, timeout: float) -> Any:  # noqa: ANN401
    return _open_pyserial(port, baudrate, timeout, parity="N")


def _apply_custom_serial_parity(ser: Any, parity_code: str) -> None:  # noqa: ANN401
    if parity_code == "N":
        return
    if not hasattr(ser, "parity"):
        with contextlib.suppress(Exception):
            ser.close()
        raise TransportError(f"serial backend does not support configuring parity={parity_code!r}")
    ser.parity = parity_code


class SerialKlineConnection(TransportConnection):
    """Half-duplex K-Line serial connection with TX echo stripping and ISO 9141 / KWP init."""

    def __init__(
        self,
        config: TransportConfig,
        *,
        serial_factory: Callable[[str, int, float], Any] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        super().__init__(config)
        self._serial_factory = serial_factory or _default_serial_factory
        self._sleep = sleep
        self._lock = threading.RLock()
        self._ser: Any = None

    @property
    def port_handle(self) -> Any:  # noqa: ANN401
        return self._ser

    def open(self) -> None:
        with self._lock:
            if self._open:
                return
            port = self.config.channel.strip()
            if not port:
                raise TransportError("serial K-Line port is empty")
            baud = int(self.config.bitrate or DEFAULT_KLINE_BAUDRATE)
            timeout = float(self.config.option("timeout_s", 0.2))
            parity_code = _parse_serial_parity(self.config.option("parity", "none"))
            try:
                if self._serial_factory is _default_serial_factory:
                    ser = _open_pyserial(port, baud, timeout, parity=parity_code)
                else:
                    ser = self._serial_factory(port, baud, timeout)
                    _apply_custom_serial_parity(ser, parity_code)
                self._ser = ser
                self._open = True
            except TransportError:
                raise
            except Exception as exc:
                raise TransportError(f"failed to open serial port {port!r}: {exc}") from exc

    def close(self) -> None:
        with self._lock:
            ser = self._ser
            self._ser = None
            self._open = False
            if ser is not None:
                with contextlib.suppress(Exception):
                    ser.close()

    def flush(self) -> None:
        with self._lock:
            ser = self._ser
            if ser is None:
                raise TransportError("serial K-Line port is not open")
            try:
                if hasattr(ser, "reset_input_buffer"):
                    ser.reset_input_buffer()
                if hasattr(ser, "reset_output_buffer"):
                    ser.reset_output_buffer()
            except TransportError:
                raise
            except Exception as exc:
                raise TransportError(f"K-Line flush failed: {exc}") from exc

    def set_baudrate(self, baudrate: int) -> None:
        with self._lock:
            ser = self._ser
            if ser is None:
                raise TransportError("serial K-Line port is not open")
            try:
                ser.baudrate = int(baudrate)
            except TransportError:
                raise
            except Exception as exc:
                raise TransportError(f"K-Line set_baudrate({baudrate}) failed: {exc}") from exc

    def _write_raw_payload(self, ser: Any, payload: bytes) -> int:  # noqa: ANN401
        written = int(ser.write(payload))
        if written != len(payload):
            raise TransportError(f"K-Line short write: {written}/{len(payload)} bytes")
        if hasattr(ser, "flush"):
            ser.flush()
        return written

    def write_bytes(self, data: bytes, *, strip_echo: bool = True) -> int:
        with self._lock:
            ser = self._ser
            if ser is None:
                raise TransportError("serial K-Line port is not open")
            if self.config.listen_only:
                raise TransportError("cannot transmit in listen-only mode")
            payload = bytes(data)
            if not payload:
                return 0
            try:
                written = self._write_raw_payload(ser, payload)
            except TransportError:
                raise
            except Exception as exc:
                raise TransportError(f"K-Line write failed: {exc}") from exc
            if strip_echo and self.config.option("strip_echo", default=True):
                baud = max(
                    300,
                    int(
                        getattr(ser, "baudrate", 0) or self.config.bitrate or DEFAULT_KLINE_BAUDRATE
                    ),
                )
                tx_duration_s = (len(payload) * 10.0) / float(baud)
                echo_timeout_s = max(
                    float(self.config.option("echo_timeout_s", 0.1)),
                    tx_duration_s + 0.15,
                )
                echo = self.read_bytes(len(payload), timeout_s=echo_timeout_s)
                if echo != payload:
                    raise TransportError(
                        f"K-Line echo mismatch: sent {payload.hex(' ')}, "
                        f"got {echo.hex(' ') or '<timeout>'}"
                    )
            return written

    def _read_bytes_until(
        self,
        ser: Any,  # noqa: ANN401
        want: int,
        deadline: float,
        *,
        had_timeout: bool,
    ) -> bytes:
        buf = bytearray()
        while len(buf) < want:
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                break
            if had_timeout:
                ser.timeout = max(0.001, remaining)
            chunk = bytes(ser.read(want - len(buf)))
            if chunk:
                buf.extend(chunk)
                continue
            rem_after = deadline - time.monotonic()
            if rem_after <= 0.0:
                break
            self._sleep(min(0.005, rem_after))
        return bytes(buf)

    def read_bytes(self, size: int, timeout_s: float = 0.2) -> bytes:
        with self._lock:
            ser = self._ser
            if ser is None:
                raise TransportError("serial K-Line port is not open")
            want = max(0, int(size))
            if want == 0:
                return b""
            had_timeout = hasattr(ser, "timeout")
            prev_timeout = getattr(ser, "timeout", None)
            try:
                deadline = time.monotonic() + max(0.001, float(timeout_s))
                return self._read_bytes_until(ser, want, deadline, had_timeout=had_timeout)
            except TransportError:
                raise
            except Exception as exc:
                raise TransportError(f"K-Line read failed: {exc}") from exc
            finally:
                if had_timeout:
                    with contextlib.suppress(Exception):
                        ser.timeout = prev_timeout

    def fast_init(self, request: bytes | None = None) -> bytes | None:
        """Send KWP2000 fast-init wake-up pulse (25 ms low, 25 ms high)."""
        with self._lock:
            ser = self._ser
            if ser is None:
                raise TransportError("serial K-Line port is not open")
            if self.config.listen_only:
                raise TransportError("cannot run K-Line fast_init in listen-only mode")
            if not hasattr(ser, "break_condition"):
                raise TransportError(
                    "serial backend does not support break_condition for fast_init"
                )
            self.flush()
            try:
                try:
                    ser.break_condition = True
                    self._sleep(0.025)
                except BaseException:
                    with contextlib.suppress(Exception):
                        ser.break_condition = False
                    raise
                ser.break_condition = False
            except TransportError:
                raise
            except Exception as exc:
                raise TransportError(f"K-Line fast_init failed: {exc}") from exc
            self._sleep(0.025)
            # Clear any 0x00 framing-error echo delivered over USB-UART during T_iniH.
            self.flush()
            if request is not None:
                self.write_bytes(request, strip_echo=True)
            return None

    def _bitbang_five_baud_address(self, ser: Any, addr: int, bit_time: float) -> None:  # noqa: ANN401
        try:
            try:
                # Start bit (low / break=True)
                ser.break_condition = True
                self._sleep(bit_time)
                # 8 data bits LSB-first (0 -> break=True, 1 -> break=False)
                for bit in range(8):
                    ser.break_condition = not bool((addr >> bit) & 1)
                    self._sleep(bit_time)
            except BaseException:
                with contextlib.suppress(Exception):
                    ser.break_condition = False
                raise
            # Stop bit (high / break=False)
            ser.break_condition = False
        except TransportError:
            raise
        except Exception as exc:
            raise TransportError(f"K-Line 5-baud init failed: {exc}") from exc

    def five_baud_init(self, address: int) -> bytes:
        """Perform ISO 9141-2 5-baud address bit-bang and return [KB1, KB2]."""
        with self._lock:
            ser = self._ser
            if ser is None:
                raise TransportError("serial K-Line port is not open")
            if self.config.listen_only:
                raise TransportError("cannot run K-Line 5-baud init in listen-only mode")
            if not hasattr(ser, "break_condition"):
                raise TransportError(
                    "serial backend does not support break_condition for 5-baud init"
                )
            self.flush()
            bit_time = 0.200
            addr = int(address) & 0xFF
            self._bitbang_five_baud_address(ser, addr, bit_time)
            self._sleep(bit_time)
            # Clear break-generated 0x00 framing noise after stop bit (before W1 + 0x55 sync).
            self.flush()

            # Read 0x55 sync byte + KB1 + KB2
            hdr = self.read_bytes(3, timeout_s=0.5)
            if len(hdr) < 3 or hdr[0] != 0x55:
                raise TransportError(
                    f"ISO 9141 5-baud init failed: expected 0x55 sync + 2 KB, got {hdr.hex(' ')}"
                )
            # ISO 9141-2 W4 delay (25..50 ms) before sending inverted KB2.
            self._sleep(0.030)
            kb2_inv = bytes([(hdr[2] ^ 0xFF) & 0xFF])
            self.write_bytes(kb2_inv, strip_echo=True)
            # Consume ECU inverted address byte (~address) when sent so frames stay aligned.
            expected_addr_inv = (addr ^ 0xFF) & 0xFF
            addr_reply = self.read_bytes(1, timeout_s=0.1)
            if addr_reply and addr_reply[0] != expected_addr_inv:
                raise TransportError(
                    "ISO 9141 5-baud init failed: expected inverted address "
                    f"0x{expected_addr_inv:02X}, got 0x{addr_reply[0]:02X}"
                )
            return bytes(hdr[1:3])


class SerialKlineTransport(TransportProvider):
    """Serial K-Line TransportProvider for FTDI / KKL USB-Serial adapters."""

    provider_id: str = "serial-kline"
    display_name: str = "Serial / K-Line (FTDI / VAG-COM KKL)"
    kind = "kline"
    capabilities = TransportCapabilities(
        can_frames=False,
        raw_tx=False,
        listen_only=False,
        kline_bytes=True,
    )

    def __init__(
        self,
        *,
        serial_factory: Callable[[str, int, float], Any] | None = None,
        port_lister: Callable[[], list[tuple[str, str]]] | None = None,
    ) -> None:
        self._serial_factory = serial_factory
        self._port_lister = port_lister

    def supported_interfaces(self) -> tuple[str, ...]:
        return ("kline", "ssm", "iso9141", "kwp2000")

    def default_config(self) -> TransportConfig:
        return TransportConfig(
            provider_id=self.provider_id,
            interface="kline",
            channel="/dev/ttyUSB0" if sys.platform != "win32" else "COM4",
            bitrate=DEFAULT_KLINE_BAUDRATE,
            listen_only=False,
            protocol="kline",
        )

    def option_specs(self) -> tuple[TransportOptionSpec, ...]:
        return (
            TransportOptionSpec(
                key="channel",
                label="Serial port",
                option_type="text",
                default="/dev/ttyUSB0" if sys.platform != "win32" else "COM4",
                placeholder="COM4 / /dev/cu.usbserial-* / /dev/ttyUSB0",
                description="FTDI / KKL serial device path",
            ),
            TransportOptionSpec(
                key="bitrate",
                label="Baud rate",
                option_type="choice",
                default=DEFAULT_KLINE_BAUDRATE,
                choices=(
                    ("4800 baud (Subaru SSM)", 4_800),
                    ("10400 baud (ISO 9141-2 / KWP2000)", 10_400),
                    ("9600 baud (Legacy K-Line)", 9_600),
                    ("19200 baud", 19_200),
                ),
                description="K-Line UART baud rate",
            ),
            TransportOptionSpec(
                key="strip_echo",
                label="Strip single-wire TX echo",
                option_type="bool",
                default=True,
                description="Read and verify echoed TX bytes on single-wire K-Line cables",
            ),
        )

    def is_available(self) -> tuple[bool, str]:
        if self._serial_factory is not None:
            return True, "Serial/K-Line (custom backend)"
        try:
            import serial  # noqa: PLC0415  # ty: ignore[import-not-found]

            ver = getattr(serial, "__version__", "")
            return True, f"pyserial {ver}".strip()
        except ImportError:
            return False, "pyserial is not installed"

    def _discover_system_ports(self) -> list[tuple[str, str]]:
        ports: list[tuple[str, str]] = []
        with contextlib.suppress(Exception):
            from serial.tools import list_ports  # noqa: PLC0415  # ty: ignore[import-not-found]

            ports.extend(
                (str(info.device), str(info.description or "")) for info in list_ports.comports()
            )
        if sys.platform != "win32" and not ports:
            dev = Path("/dev")
            if dev.is_dir():
                for pattern in ("cu.usbserial*", "cu.usbmodem*", "ttyUSB*", "ttyACM*"):
                    ports.extend((str(p), "USB serial") for p in sorted(dev.glob(pattern)))
        return ports

    def discover(self) -> list[DiscoveredDevice]:
        found: list[DiscoveredDevice] = []
        seen: set[str] = set()
        raw_ports = (
            self._port_lister() if self._port_lister is not None else self._discover_system_ports()
        )
        for port, desc in raw_ports:
            if not port or port in seen:
                continue
            seen.add(port)
            label = f"Serial: {port}" if not desc or desc == port else f"Serial: {port} ({desc})"
            found.append(
                DiscoveredDevice(
                    provider_id=self.provider_id,
                    interface="kline",
                    channel=port,
                    label=label,
                    protocol_hint="kline",
                    details={"port": port, "description": desc},
                )
            )
        return found

    def open(self, config: TransportConfig) -> SerialKlineConnection:
        iface = (config.interface or "kline").strip().lower()
        default_baud = (
            ISO9141_BAUDRATE if iface in ("iso9141", "kwp2000") else DEFAULT_KLINE_BAUDRATE
        )
        raw_baud = int(config.bitrate or 0)
        baud = default_baud if raw_baud <= 0 or raw_baud == DEFAULT_BITRATE else raw_baud
        normalized = TransportConfig(
            provider_id=self.provider_id,
            interface=iface,
            channel=config.channel.strip(),
            bitrate=baud,
            listen_only=bool(config.listen_only),
            reset_channel=False,
            protocol=config.protocol or "kline",
            options=dict(config.options),
        )
        conn = SerialKlineConnection(normalized, serial_factory=self._serial_factory)
        conn.open()
        return conn
