"""Thin ``nulz.telemetry.dynamic`` compatibility shim over ``nulz_telemetry.dynamic``."""

from __future__ import annotations

from nulz_studio_sdk.dynamic_watch import (
    CanWatchConnection,
    DynamicWatchProfileOption,
    DynamicWatchTransportMode,
    StudioDynamicWatchProvider,
    canonical_watch_key,
    provider_ecu_profiles,
    provider_protocol_ids,
    provider_transport_mode,
)
from nulz_telemetry.dynamic import (
    DynamicBinding,
    DynamicBindingKind,
    DynamicSignalCatalog,
    DynamicSignalDef,
    DynamicWatchCapabilities,
    DynamicWatchPlan,
    DynamicWatchPreset,
    DynamicWatchProvider,
    DynamicWatchRegistry,
    DynamicWatchStatus,
    ReadSafety,
    decode_watch_group_payload,
    load_dynamic_catalog,
    pack_dynamic_groups,
)

__all__ = [
    "CanWatchConnection",
    "DynamicBinding",
    "DynamicBindingKind",
    "DynamicSignalCatalog",
    "DynamicSignalDef",
    "DynamicWatchCapabilities",
    "DynamicWatchPlan",
    "DynamicWatchPreset",
    "DynamicWatchProfileOption",
    "DynamicWatchProvider",
    "DynamicWatchRegistry",
    "DynamicWatchStatus",
    "DynamicWatchTransportMode",
    "ReadSafety",
    "StudioDynamicWatchProvider",
    "canonical_watch_key",
    "decode_watch_group_payload",
    "load_dynamic_catalog",
    "pack_dynamic_groups",
    "provider_ecu_profiles",
    "provider_protocol_ids",
    "provider_transport_mode",
]
