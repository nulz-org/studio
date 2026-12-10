"""Serial / K-Line TransportProvider for FTDI / VAG-COM KKL adapters (SSM, ISO 9141-2, KWP2000)."""

from __future__ import annotations

from pathlib import Path
import sys
import time
from typing import Any, Callable

from tools.can_dashboard.transport.base import (
    DiscoveredDevice,
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportError,
    TransportOptionSpec,
    TransportProvider,
)

DEFAULT_KLINE_BAUDRATE = 4800  # Subaru SSM default; ISO 9141-2 / KWP2000 uses 10400.


def _default_serial_factory(port: str, baudrate: int, timeout: float) -> Any:
    try:
        import serial
    except ImportError as exc:
        raise TransportError(
            "pyserial is not installed; install pyserial for Serial/K-Line adapters"
        ) from exc
    return serial.Serial(
        port=port,
        baudrate=int(baudrate),
        bytesize=8,
        parity="N",
        stopbits=1,
        timeout=float(timeout),
        write_timeout=max(0.5, float(timeout)),
    )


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
        self._ser: Any = None

    @property
    def port_handle(self) -> Any:
        return self._ser

    def open(self) -> None:
        if self._open:
            return
        port = self.config.channel.strip()
        if not port:
            raise TransportError("serial K-Line port is empty")
        baud = int(self.config.bitrate or DEFAULT_KLINE_BAUDRATE)
        timeout = float(self.config.option("timeout_s", 0.2))
        try:
            self._ser = self._serial_factory(port, baud, timeout)
            self._open = True
        except TransportError:
            raise
        except Exception as exc:
            raise TransportError(f"failed to open serial port {port!r}: {exc}") from exc

    def close(self) -> None:
        ser = self._ser
        self._ser = None
        self._open = False
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass

    def flush(self) -> None:
        if self._ser is None:
            raise TransportError("serial K-Line port is not open")
        if hasattr(self._ser, "reset_input_buffer"):
            self._ser.reset_input_buffer()
        if hasattr(self._ser, "reset_output_buffer"):
            self._ser.reset_output_buffer()

    def set_baudrate(self, baudrate: int) -> None:
        if self._ser is None:
            raise TransportError("serial K-Line port is not open")
        self._ser.baudrate = int(baudrate)

    def write_bytes(self, data: bytes, *, strip_echo: bool = True) -> int:
        if self._ser is None:
            raise TransportError("serial K-Line port is not open")
        payload = bytes(data)
        if not payload:
            return 0
        written = int(self._ser.write(payload))
        if hasattr(self._ser, "flush"):
            self._ser.flush()
        if strip_echo and self.config.option("strip_echo", True):
            echo = self.read_bytes(len(payload), timeout_s=float(self.config.option("echo_timeout_s", 0.1)))
            if echo and echo != payload:
                raise TransportError(
                    f"K-Line echo mismatch: sent {payload.hex(' ')}, got {echo.hex(' ')}"
                )
        return written

    def read_bytes(self, size: int, timeout_s: float = 0.2) -> bytes:
        if self._ser is None:
            raise TransportError("serial K-Line port is not open")
        want = max(0, int(size))
        if want == 0:
            return b""
        prev_timeout = getattr(self._ser, "timeout", None)
        if hasattr(self._ser, "timeout"):
            self._ser.timeout = max(0.001, float(timeout_s))
        try:
            buf = bytearray()
            deadline = time.monotonic() + max(0.001, float(timeout_s))
            while len(buf) < want:
                chunk = bytes(self._ser.read(want - len(buf)))
                if chunk:
                    buf.extend(chunk)
                    continue
                if time.monotonic() >= deadline:
                    break
            return bytes(buf)
        finally:
            if prev_timeout is not None and hasattr(self._ser, "timeout"):
                self._ser.timeout = prev_timeout

    def fast_init(self) -> None:
        """Send KWP2000 fast-init wake-up pulse (25 ms low, 25 ms high)."""
        if self._ser is None:
            raise TransportError("serial K-Line port is not open")
        self.flush()
        if hasattr(self._ser, "break_condition"):
            self._ser.break_condition = True
            self._sleep(0.025)
            self._ser.break_condition = False
            self._sleep(0.025)
        else:
            raise TransportError("serial backend does not support break_condition for fast_init")

    def five_baud_init(self, address: int) -> bytes:
        """Perform ISO 9141-2 5-baud address bit-bang and return [sync, kb1, kb2]."""
        if self._ser is None:
            raise TransportError("serial K-Line port is not open")
        if not hasattr(self._ser, "break_condition"):
            raise TransportError("serial backend does not support break_condition for 5-baud init")
        self.flush()
        bit_time = 0.200
        # Start bit (low / break=True)
        self._ser.break_condition = True
        self._sleep(bit_time)
        # 8 data bits LSB-first (0 -> break=True, 1 -> break=False)
        addr = int(address) & 0xFF
        for bit in range(8):
            self._ser.break_condition = not bool((addr >> bit) & 1)
            self._sleep(bit_time)
        # Stop bit (high / break=False)
        self._ser.break_condition = False
        self._sleep(bit_time)

        # Read 0x55 sync byte + KB1 + KB2
        hdr = self.read_bytes(3, timeout_s=0.5)
        if len(hdr) < 3 or hdr[0] != 0x55:
            raise TransportError(f"ISO 9141 5-baud init failed: expected 0x55 sync + 2 KB, got {hdr.hex(' ')}")
        kb2_inv = bytes([(hdr[2] ^ 0xFF) & 0xFF])
        self.write_bytes(kb2_inv, strip_echo=True)
        return hdr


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
                    ("9600 baud (Nissan Consult-I)", 9_600),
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
            import serial

            ver = getattr(serial, "__version__", "")
            return True, f"pyserial {ver}".strip()
        except ImportError:
            return False, "pyserial is not installed"

    def discover(self) -> list[DiscoveredDevice]:
        found: list[DiscoveredDevice] = []
        seen: set[str] = set()

        def _add(port: str, desc: str) -> None:
            if not port or port in seen:
                return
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

        if self._port_lister is not None:
            for port, desc in self._port_lister():
                _add(port, desc)
            return found

        try:
            from serial.tools import list_ports

            for info in list_ports.comports():
                _add(str(info.device), str(info.description or ""))
        except Exception:
            pass

        if sys.platform != "win32" and not found:
            dev = Path("/dev")
            if dev.is_dir():
                for pattern in ("cu.usbserial*", "cu.usbmodem*", "ttyUSB*", "ttyACM*"):
                    for p in sorted(dev.glob(pattern)):
                        _add(str(p), "USB serial")
        return found

    def open(self, config: TransportConfig) -> SerialKlineConnection:
        normalized = TransportConfig(
            provider_id=self.provider_id,
            interface=(config.interface or "kline").strip().lower(),
            channel=config.channel.strip(),
            bitrate=int(config.bitrate or DEFAULT_KLINE_BAUDRATE),
            listen_only=False,
            reset_channel=False,
            protocol=config.protocol or "kline",
            options=dict(config.options),
        )
        conn = SerialKlineConnection(normalized, serial_factory=self._serial_factory)
        conn.open()
        return conn
