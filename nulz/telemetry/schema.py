"""Thin ``nulz.telemetry.schema`` compatibility shim over ``nulz_telemetry.schema``."""

from __future__ import annotations

from nulz_telemetry.schema import (
    ControlSpec,
    DerivedChannelDef,
    FrameDef,
    MuxSelectorDef,
    PollSignalDef,
    SignalDef,
    SignalPlacement,
    TELEMETRY_DEF_SCHEMA,
    TelemetryDef,
    TelemetryDefError,
    TelemetryFrameDecoder,
    VariantRule,
    WireIdentitySpec,
    compute_wire_crc16,
    crc16_ccitt_false,
    load_telemetry_def,
    resolve_variant,
)

__all__ = [
    "ControlSpec",
    "DerivedChannelDef",
    "FrameDef",
    "MuxSelectorDef",
    "PollSignalDef",
    "SignalDef",
    "SignalPlacement",
    "TELEMETRY_DEF_SCHEMA",
    "TelemetryDef",
    "TelemetryDefError",
    "TelemetryFrameDecoder",
    "VariantRule",
    "WireIdentitySpec",
    "compute_wire_crc16",
    "crc16_ccitt_false",
    "load_telemetry_def",
    "resolve_variant",
]
