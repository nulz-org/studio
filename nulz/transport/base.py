"""Abstract transport interfaces and registry (re-exported from nulz_studio_sdk)."""

from __future__ import annotations

from nulz_studio_sdk.transport import (
    DiscoveredDevice,
    ExternalChannelDef,
    ExternalSensorSample,
    OptionType,
    TransportCapabilities,
    TransportConfig,
    TransportConnection,
    TransportError,
    TransportKind,
    TransportOptionSpec,
    TransportProvider,
    TransportRegistry,
    UnsupportedProtocolError,
    is_unsupported_protocol_error,
)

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
