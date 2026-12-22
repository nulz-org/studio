"""External auxiliary sensor TransportProvider (Wideband O2, GPS NMEA, UDP JSON/KV).

Provides pluggable parsers and a non-blocking ``ExternalSensorConnection`` so
external wideband O2 controllers (Innovate MTS, AEM UEGO Serial, AEM X-Series
CAN), NMEA 0183 GPS receivers, and generic UDP JSON/KV inputs merge directly
onto the session timeline and record alongside ECU channels.
"""

from __future__ import annotations

import contextlib
import socket
from typing import TYPE_CHECKING, Any

from nulz.model import DEFAULT_BITRATE, FrameRecord
from nulz.transport.base import (
    DiscoveredDevice,
    ExternalChannelDef,
    ExternalSensorSample,
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportError,
    TransportOptionSpec,
    TransportProvider,
)
from nulz.transport.external_sensor_parsers import (
    AEM_XSERIES_DEFAULT_CAN_ID,
    DEFAULT_STOICH_AFR,
    DEFAULT_UDP_SENSOR_HOST,
    DEFAULT_UDP_SENSOR_PORT,
    MAX_MLG_LABEL_BYTES,
    MAX_UDP_DYNAMIC_CHANNELS,
    AemUegoSerialParser,
    AemXSeriesCanParser,
    ExternalSensorParser,
    InnovateMtsParser,
    NmeaGpsParser,
    UdpJsonSensorParser,
    create_external_parser,
    make_external_label,
    sanitize_external_key,
)

if TYPE_CHECKING:
    from collections.abc import Callable


def _open_pyserial_port(port: str, baudrate: int, timeout: float) -> Any:  # noqa: ANN401
    try:
        import serial  # noqa: PLC0415  # ty: ignore[import-not-found]
    except ImportError as exc:
        raise TransportError(
            "pyserial is not installed; install pyserial for serial external sensors"
        ) from exc
    return serial.Serial(port=port, baudrate=baudrate, timeout=timeout)


class ExternalSensorConnection(TransportConnection):
    """Active auxiliary sensor connection backed by UDP socket, serial port, or CAN tap."""

    def __init__(
        self,
        config: TransportConfig,
        *,
        parser: ExternalSensorParser | None = None,
        serial_factory: Callable[[str, int, float], Any] | None = None,
        socket_factory: Callable[[], Any] | None = None,
    ) -> None:
        super().__init__(config)
        self.parser = parser or create_external_parser(
            config.interface,
            source_id=str(config.option("source_id") or config.interface),
            channel=config.channel,
            options=config.options,
        )
        self._serial_factory = serial_factory
        self._socket_factory = socket_factory
        self._sock: Any = None
        self._ser: Any = None
        self._bound_port: int | None = None

    @property
    def bound_port(self) -> int | None:
        return self._bound_port

    def channel_defs(self) -> tuple[ExternalChannelDef, ...]:
        return self.parser.channel_defs()

    def _is_still_open(self) -> bool:
        return self._open

    def open(self) -> None:
        if self._open:
            return
        iface = (self.config.interface or "udp_json").strip().lower()
        if iface == "aem_xseries_can":
            # CAN-tapped wideband receives frames pushed from the active CAN source.
            self._open = True
            return
        if iface == "udp_json" or str(self.config.channel).lower().startswith("udp://"):
            self._open_udp()
            return
        self._open_serial(iface)

    def _open_udp(self) -> None:
        host, port = self._parse_udp_endpoint(self.config.channel)
        sock = (
            self._socket_factory()
            if self._socket_factory is not None
            else socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        )
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
            sock.settimeout(0.05)
            addr = sock.getsockname()
            self._bound_port = int(addr[1]) if isinstance(addr, tuple) and len(addr) >= 2 else port
        except Exception as exc:
            with contextlib.suppress(Exception):
                sock.close()
            raise TransportError(f"failed to bind UDP sensor on {host}:{port}: {exc}") from exc
        self._sock = sock
        self._open = True

    def _open_serial(self, iface: str) -> None:
        port_name = self.config.channel.strip()
        if not port_name:
            raise TransportError(f"{iface} serial port is empty")
        default_baud = 19200 if iface == "innovate_mts" else 9600
        raw_baud = int(self.config.bitrate or 0)
        baud = default_baud if raw_baud <= 0 or raw_baud == DEFAULT_BITRATE else raw_baud
        factory = self._serial_factory or _open_pyserial_port
        try:
            self._ser = factory(port_name, baud, 0.05)
            self._open = True
        except TransportError:
            raise
        except Exception as exc:
            raise TransportError(
                f"failed to open external sensor port {port_name!r}: {exc}"
            ) from exc

    @staticmethod
    def _parse_udp_endpoint(raw: str) -> tuple[str, int]:
        text = str(raw or "").strip()
        if text.lower().startswith("udp://"):
            text = text[6:]
        if not text:
            return DEFAULT_UDP_SENSOR_HOST, DEFAULT_UDP_SENSOR_PORT
        if ":" in text:
            host_part, port_part = text.rsplit(":", 1)
            host = host_part.strip() or DEFAULT_UDP_SENSOR_HOST
            try:
                port = int(port_part.strip())
            except ValueError as exc:
                raise TransportError(f"invalid UDP sensor port in {raw!r}") from exc
            if not (0 <= port <= 65535):
                raise TransportError(f"UDP sensor port out of range: {port}")
            return host, port
        try:
            port = int(text)
            if 0 <= port <= 65535:
                return DEFAULT_UDP_SENSOR_HOST, port
        except ValueError:
            pass
        return text, DEFAULT_UDP_SENSOR_PORT

    def close(self) -> None:
        self._open = False
        sock = self._sock
        self._sock = None
        self._bound_port = None
        if sock is not None:
            with contextlib.suppress(Exception):
                sock.close()
        ser = self._ser
        self._ser = None
        if ser is not None:
            with contextlib.suppress(Exception):
                ser.close()

    def feed_can_frame(
        self, frame: FrameRecord, *, now: float | None = None
    ) -> list[ExternalSensorSample]:
        return self.parser.feed_can_frame(frame, now=now)

    def _poll_udp_samples(self, sock: Any, timeout_s: float) -> list[ExternalSensorSample]:  # noqa: ANN401
        try:
            sock.settimeout(max(0.001, float(timeout_s)))
            payload, _addr = sock.recvfrom(4096)
        except (TimeoutError, BlockingIOError):
            return []
        except OSError as exc:
            if not self._is_still_open():
                return []
            raise TransportError(f"UDP sensor receive failed: {exc}") from exc
        return list(self.parser.feed_bytes(payload)) if payload else []

    def _poll_serial_samples(self, ser: Any, timeout_s: float) -> list[ExternalSensorSample]:  # noqa: ANN401
        try:
            if hasattr(ser, "timeout"):
                ser.timeout = max(0.001, float(timeout_s))
            chunk = bytes(ser.read(256))
        except Exception as exc:
            if not self._is_still_open():
                return []
            raise TransportError(f"serial sensor receive failed: {exc}") from exc
        return self.parser.feed_bytes(chunk) if chunk else []

    def poll_samples(self, timeout_s: float = 0.05) -> list[ExternalSensorSample]:
        if not self._open:
            raise TransportError("external sensor connection is not open")
        if self._sock is not None:
            return self._poll_udp_samples(self._sock, timeout_s)
        if self._ser is not None:
            return self._poll_serial_samples(self._ser, timeout_s)
        return []


class ExternalSensorTransport(TransportProvider):
    """Auxiliary sensor TransportProvider (Innovate/AEM wideband O2, GPS NMEA, UDP JSON/KV)."""

    provider_id: str = "external-sensor"
    display_name: str = "External Sensors (Wideband O2 / GPS NMEA / UDP)"
    kind = "external_sensor"
    capabilities = TransportCapabilities(
        can_frames=False,
        raw_tx=False,
        listen_only=True,
        external_channels=True,
    )

    def __init__(
        self,
        *,
        serial_factory: Callable[[str, int, float], Any] | None = None,
        socket_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._serial_factory = serial_factory
        self._socket_factory = socket_factory

    def supported_interfaces(self) -> tuple[str, ...]:
        return ("udp_json", "innovate_mts", "aem_uego_serial", "aem_xseries_can", "nmea_gps")

    def option_specs(self) -> tuple[TransportOptionSpec, ...]:
        return (
            TransportOptionSpec(
                key="interface",
                label="Sensor protocol",
                option_type="choice",
                default="udp_json",
                choices=(
                    ("UDP JSON / key=value", "udp_json"),
                    ("Innovate MTS Wideband (LC-1/LC-2/LM-2)", "innovate_mts"),
                    ("AEM UEGO Wideband (ASCII Serial)", "aem_uego_serial"),
                    ("AEM X-Series Wideband (CAN 0x180)", "aem_xseries_can"),
                    ("GPS NMEA 0183", "nmea_gps"),
                ),
                description="External sensor wire protocol",
            ),
            TransportOptionSpec(
                key="channel",
                label="Port / UDP endpoint",
                option_type="text",
                default=f"{DEFAULT_UDP_SENSOR_HOST}:{DEFAULT_UDP_SENSOR_PORT}",
                placeholder="127.0.0.1:47830 / COM5 / /dev/ttyUSB0",
                description="UDP host:port or serial device path",
            ),
        )

    def discover(self) -> list[DiscoveredDevice]:
        return [
            DiscoveredDevice(
                provider_id=self.provider_id,
                interface="udp_json",
                channel=f"{DEFAULT_UDP_SENSOR_HOST}:{DEFAULT_UDP_SENSOR_PORT}",
                label=f"UDP Sensor: {DEFAULT_UDP_SENSOR_HOST}:{DEFAULT_UDP_SENSOR_PORT}",
                protocol_hint="external_sensor",
            ),
            DiscoveredDevice(
                provider_id=self.provider_id,
                interface="aem_xseries_can",
                channel=f"0x{AEM_XSERIES_DEFAULT_CAN_ID:03X}",
                label=f"AEM X-Series CAN Wideband (0x{AEM_XSERIES_DEFAULT_CAN_ID:03X})",
                protocol_hint="external_sensor",
            ),
        ]

    def open(self, config: TransportConfig) -> ExternalSensorConnection:
        iface = (config.interface or "udp_json").strip().lower()
        normalized = TransportConfig(
            provider_id=self.provider_id,
            interface=iface,
            channel=config.channel.strip(),
            bitrate=int(config.bitrate or 0),
            listen_only=True,
            reset_channel=False,
            protocol=iface,
            options=dict(config.options),
        )
        conn = ExternalSensorConnection(
            normalized,
            serial_factory=self._serial_factory,
            socket_factory=self._socket_factory,
        )
        conn.open()
        return conn


__all__ = [
    "AEM_XSERIES_DEFAULT_CAN_ID",
    "DEFAULT_STOICH_AFR",
    "DEFAULT_UDP_SENSOR_HOST",
    "DEFAULT_UDP_SENSOR_PORT",
    "MAX_MLG_LABEL_BYTES",
    "MAX_UDP_DYNAMIC_CHANNELS",
    "AemUegoSerialParser",
    "AemXSeriesCanParser",
    "ExternalSensorConnection",
    "ExternalSensorParser",
    "ExternalSensorTransport",
    "InnovateMtsParser",
    "NmeaGpsParser",
    "UdpJsonSensorParser",
    "create_external_parser",
    "make_external_label",
    "sanitize_external_key",
]
