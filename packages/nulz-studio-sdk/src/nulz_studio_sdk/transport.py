"""Pluggable multi-adapter TransportProvider contract, descriptors, and registry."""

from __future__ import annotations

import contextlib
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Self

from nulz_studio_sdk.records import DEFAULT_BITRATE, FrameRecord

if TYPE_CHECKING:
    from collections.abc import Sequence


TransportKind = Literal["can", "kline", "external_sensor"]
OptionType = Literal["text", "int", "choice", "bool"]


class TransportError(RuntimeError):
    """Base error raised by transport discovery, open, send, or receive operations."""

    @property
    def is_unsupported_protocol(self) -> bool:
        """Return True when the adapter does not support the requested bus protocol."""
        return False


class UnsupportedProtocolError(TransportError):
    """Raised when an adapter does not support the requested bus protocol."""

    @property
    def is_unsupported_protocol(self) -> bool:
        return True


def is_unsupported_protocol_error(exc: BaseException) -> bool:
    """Return True when ``exc`` indicates an unsupported bus protocol rather than I/O failure."""
    return isinstance(exc, TransportError) and bool(exc.is_unsupported_protocol)


@dataclass(frozen=True)
class TransportCapabilities:
    """Feature flags advertised by a TransportProvider."""

    can_frames: bool = False
    raw_tx: bool = False
    listen_only: bool = False
    isotp_native: bool = False
    kline_bytes: bool = False
    external_channels: bool = False


@dataclass(frozen=True)
class TransportOptionSpec:
    """Declarative session-only configuration field for UI rendering."""

    key: str
    label: str
    option_type: OptionType = "text"
    default: Any = ""
    choices: tuple[tuple[str, Any], ...] = ()
    placeholder: str = ""
    description: str = ""


@dataclass(frozen=True)
class DiscoveredDevice:
    """One adapter, interface, serial port, or J2534 DLL discovered on the host."""

    provider_id: str
    interface: str
    channel: str
    label: str
    protocol_hint: str = "can"
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TransportConfig:
    """Session-only transport connection configuration (never persisted to settings.json)."""

    provider_id: str = "python-can"
    interface: str = "pcan"
    channel: str = "PCAN_USBBUS1"
    bitrate: int = DEFAULT_BITRATE
    listen_only: bool = False
    reset_channel: bool = False
    protocol: str = "can"
    options: dict[str, Any] = field(default_factory=dict)

    def option(self, key: str, default: Any = None) -> Any:  # noqa: ANN401
        return self.options.get(key, default)


@dataclass(frozen=True)
class ExternalChannelDef:
    """Metadata describing one channel produced by an external sensor input."""

    key: str
    label: str
    unit: str = ""
    digits: int = 2
    group: str = "External Sensors"
    description: str = ""


@dataclass(frozen=True)
class ExternalSensorSample:
    """One timestamped measurement bundle from an auxiliary sensor."""

    source_id: str
    timestamp: float
    values: dict[str, float]


class TransportConnection(ABC):
    """Active handle to an opened CAN, J2534, K-Line, or external sensor transport."""

    supports_non_intrusive_vbatt: bool = False

    @property
    def supports_nonblocking_burst_drain(self) -> bool:
        """Return True when ``recv_frame(timeout_s=0.0)`` can safely drain bursts."""
        return True

    @property
    def hardware_isotp_max_pdu_size(self) -> int | None:
        """Return max hardware ISO-TP PDU size in bytes when supported by the adapter."""
        return None

    @property
    def hardware_isotp_pad_byte(self) -> int | None:
        """Return active hardware ISO-TP pad byte (0..255) or None when unpadded."""
        return None

    @property
    def prefers_atomic_isotp_request(self) -> bool:
        """Return True when hardware ISO-TP should use atomic ``request_isotp()`` calls."""
        return False

    @property
    def handles_nrc78_in_atomic_request(self) -> bool:
        """Return True when atomic ``request_isotp()`` loops over NRC 0x78 internally."""
        return False

    def __init__(self, config: TransportConfig) -> None:
        self.config = config
        self._open = False

    @property
    def is_open(self) -> bool:
        return self._open

    @abstractmethod
    def open(self) -> None:
        """Open the underlying adapter/interface handle."""

    @abstractmethod
    def close(self) -> None:
        """Release all OS/driver resources cleanly (idempotent)."""

    def is_transient_error(self, error: Exception) -> bool:
        """Return True if a receive error is recoverable without tearing down the link."""
        _ = error
        return False

    def flush(self) -> None:  # noqa: B027
        """Clear buffered RX/TX frames or bytes when supported by the transport."""

    def recv_frame(self, timeout_s: float = 0.1) -> FrameRecord | None:
        raise NotImplementedError(f"{type(self).__name__} does not support CAN frames")

    def send_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        is_remote_frame: bool = False,
        timeout_s: float = 0.1,
    ) -> None:
        raise NotImplementedError(f"{type(self).__name__} does not support CAN TX")

    def send_isotp(
        self,
        tx_id: int,
        payload: bytes,
        *,
        is_extended_id: bool = False,
        timeout_s: float = 1.0,
    ) -> None:
        raise NotImplementedError(f"{type(self).__name__} does not support native ISO-TP")

    def recv_isotp(
        self,
        rx_id: int,
        *,
        timeout_s: float = 1.0,
    ) -> bytes | None:
        raise NotImplementedError(f"{type(self).__name__} does not support native ISO-TP")

    def bulk_isotp_session(self) -> contextlib.AbstractContextManager[None]:
        """Optional context manager enabling faster NRC-0x78-free bulk ISO-TP transfers."""
        return contextlib.nullcontext()

    def write_bytes(self, data: bytes, *, strip_echo: bool = True) -> int:
        raise NotImplementedError(f"{type(self).__name__} does not support K-Line bytes")

    def read_bytes(self, size: int, timeout_s: float = 0.2) -> bytes:
        raise NotImplementedError(f"{type(self).__name__} does not support K-Line bytes")

    def set_baudrate(self, baudrate: int) -> None:
        raise NotImplementedError(f"{type(self).__name__} does not support baudrate changes")

    def fast_init(self, request: bytes | None = None) -> bytes | None:
        raise NotImplementedError(f"{type(self).__name__} does not support K-Line fast init")

    def five_baud_init(self, address: int) -> bytes:
        raise NotImplementedError(f"{type(self).__name__} does not support 5-baud init")

    def read_battery_voltage(self) -> float | None:
        """Return OBD pin-16 battery voltage in Volts when supported by the adapter."""
        return None

    def set_programming_voltage(self, pin: int, voltage_mv: int) -> None:
        del pin, voltage_mv
        raise NotImplementedError(
            f"{type(self).__name__} does not support programming voltage control"
        )

    def disable_programming_voltage(self, pin: int | None = None) -> None:
        del pin
        raise NotImplementedError(
            f"{type(self).__name__} does not support programming voltage control"
        )

    def channel_defs(self) -> tuple[ExternalChannelDef, ...]:
        return ()

    def poll_samples(self, timeout_s: float = 0.1) -> list[ExternalSensorSample]:
        raise NotImplementedError(f"{type(self).__name__} does not support external samples")

    def __enter__(self) -> Self:
        self.open()
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        self.close()


class TransportProvider(ABC):
    """Plugin descriptor and connection factory for one adapter/input family."""

    provider_id: str = ""
    display_name: str = ""
    kind: TransportKind = "can"
    capabilities: TransportCapabilities = TransportCapabilities()

    def supported_interfaces(self) -> tuple[str, ...]:
        return ()

    def live_can_interfaces(self) -> tuple[str, ...]:
        """Interfaces on this provider that support raw CAN ``recv_frame()`` streaming."""
        if not self.capabilities.can_frames:
            return ()
        return self.supported_interfaces()

    def supports_hardware_listen_only(self, interface: str | None = None) -> bool:
        """Return True if ``interface`` enforces silent/no-ACK listen-only in hardware."""
        del interface
        return bool(self.capabilities.listen_only)

    def option_specs(self) -> tuple[TransportOptionSpec, ...]:
        return ()

    def default_config(self) -> TransportConfig:
        ifaces = self.supported_interfaces()
        return TransportConfig(
            provider_id=self.provider_id,
            interface=ifaces[0] if ifaces else self.provider_id,
        )

    def is_available(self) -> tuple[bool, str]:
        return True, "available"

    def discover(self) -> list[DiscoveredDevice]:
        return []

    @abstractmethod
    def open(self, config: TransportConfig) -> TransportConnection:
        """Create and open a ``TransportConnection`` for ``config``."""


class TransportRegistry:
    """Ordered registry of available ``TransportProvider`` plugins."""

    def __init__(self, providers: Sequence[TransportProvider] = ()) -> None:
        self._providers: dict[str, TransportProvider] = {}
        self._order: list[str] = []
        for provider in providers:
            self.register(provider)

    def register(self, provider: TransportProvider) -> None:
        pid = provider.provider_id.strip().lower()
        if not pid:
            raise ValueError("TransportProvider.provider_id cannot be empty")
        if pid not in self._providers:
            self._order.append(pid)
        self._providers[pid] = provider

    def unregister(self, provider_id: str) -> None:
        key = provider_id.strip().lower()
        self._providers.pop(key, None)
        if key in self._order:
            self._order.remove(key)

    def get(self, provider_id: str) -> TransportProvider:
        key = provider_id.strip().lower()
        prov = self._providers.get(key)
        if prov is None:
            raise KeyError(f"Unknown transport provider: {provider_id!r}")
        return prov

    def providers(self, *, kind: TransportKind | None = None) -> tuple[TransportProvider, ...]:
        items = [self._providers[pid] for pid in self._order if pid in self._providers]
        if kind is not None:
            items = [p for p in items if p.kind == kind]
        return tuple(items)

    def discover_all(self, *, kind: TransportKind | None = None) -> list[DiscoveredDevice]:
        found: list[DiscoveredDevice] = []
        for provider in self.providers(kind=kind):
            with contextlib.suppress(Exception):
                found.extend(provider.discover())
        return found

    def open(self, config: TransportConfig) -> TransportConnection:
        return self.get(config.provider_id).open(config)

    def describe_providers(self, *, kind: TransportKind | None = None) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for prov in self.providers(kind=kind):
            avail, detail = prov.is_available()
            rows.append(
                {
                    "provider_id": prov.provider_id,
                    "display_name": prov.display_name,
                    "kind": prov.kind,
                    "available": avail,
                    "detail": detail,
                    "interfaces": list(prov.supported_interfaces()),
                    "capabilities": {
                        "can_frames": prov.capabilities.can_frames,
                        "raw_tx": prov.capabilities.raw_tx,
                        "listen_only": prov.capabilities.listen_only,
                        "isotp_native": prov.capabilities.isotp_native,
                        "kline_bytes": prov.capabilities.kline_bytes,
                        "external_channels": prov.capabilities.external_channels,
                    },
                }
            )
        return rows


__all__ = [
    "DiscoveredDevice",
    "ExternalChannelDef",
    "ExternalSensorSample",
    "OptionType",
    "TransportCapabilities",
    "TransportConfig",
    "TransportConnection",
    "TransportError",
    "TransportKind",
    "TransportOptionSpec",
    "TransportProvider",
    "TransportRegistry",
    "UnsupportedProtocolError",
    "is_unsupported_protocol_error",
]
