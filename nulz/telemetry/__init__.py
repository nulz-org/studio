"""Universal toolkit-free declarative telemetry engine (Layers 0-2).

Re-exports the shared ``nulz-telemetry`` package and provides workbench
adapters converting ``ChannelDef`` / ``TelemetryDef`` into ``ChannelSpec``.
"""

from __future__ import annotations

from nulz_telemetry.codecs import (
    STANDARD_SEMANTICS,
    BitmaskCodec,
    BitNumbering,
    ByteOrder,
    ChannelDef,
    ChannelKind,
    ChannelLookup,
    EnumCodec,
    ExprCodec,
    LinearCodec,
    Lut1DCodec,
    PackedCodec,
    ValueCodec,
    channel_def_from_dict,
    codec_from_dict,
    codec_to_dict,
    evaluate_scale_expression,
    extract_bits,
)
from nulz_telemetry.schema import (
    TELEMETRY_DEF_SCHEMA,
    ControlSpec,
    DerivedChannelDef,
    FrameDef,
    MuxSelectorDef,
    PollSignalDef,
    SignalDef,
    SignalPlacement,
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

from nulz.channels import ChannelSpec
from nulz.telemetry.dynamic import (
    CanWatchConnection,
    DynamicBinding,
    DynamicBindingKind,
    DynamicSignalCatalog,
    DynamicSignalDef,
    DynamicWatchCapabilities,
    DynamicWatchPlan,
    DynamicWatchPreset,
    DynamicWatchProfileOption,
    DynamicWatchProvider,
    DynamicWatchRegistry,
    DynamicWatchStatus,
    DynamicWatchTransportMode,
    ReadSafety,
    StudioDynamicWatchProvider,
    canonical_watch_key,
    decode_watch_group_payload,
    load_dynamic_catalog,
    pack_dynamic_groups,
    provider_ecu_profiles,
    provider_protocol_ids,
    provider_transport_mode,
)


def channel_def_to_spec(
    channel: ChannelDef,
    *,
    source: str = "telemetry",
    raw_name: str = "",
) -> ChannelSpec:
    """Convert a ``nulz_telemetry.ChannelDef`` into a workbench ``ChannelSpec``."""
    return ChannelSpec(
        key=channel.key,
        label=channel.label,
        group=channel.group,
        unit=channel.unit,
        digits=channel.digits,
        alias=channel.effective_alias,
        numeric=channel.is_numeric,
        hexadecimal=channel.hexadecimal,
        description=channel.description,
        source=source,
        raw_name=raw_name or channel.key,
        semantics=channel.semantics,
        semantic_priority=channel.semantic_priority,
        base_unit=channel.unit,
        logparam=channel.logparam,
        unit_choices=channel.unit_choices,
    )


def telemetry_def_channel_specs(
    tdef: TelemetryDef,
    *,
    source: str = "telemetry",
) -> tuple[ChannelSpec, ...]:
    """Project all channels of a ``TelemetryDef`` v1 into workbench ``ChannelSpec`` entries."""
    raw_names = tdef.raw_names_by_key()
    return tuple(
        channel_def_to_spec(ch, source=source, raw_name=raw_names.get(ch.key, ch.key))
        for ch in tdef.all_channel_defs()
    )


__all__ = [
    "STANDARD_SEMANTICS",
    "TELEMETRY_DEF_SCHEMA",
    "BitNumbering",
    "BitmaskCodec",
    "ByteOrder",
    "CanWatchConnection",
    "ChannelDef",
    "ChannelKind",
    "ChannelLookup",
    "ControlSpec",
    "DerivedChannelDef",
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
    "EnumCodec",
    "ExprCodec",
    "FrameDef",
    "LinearCodec",
    "Lut1DCodec",
    "MuxSelectorDef",
    "PackedCodec",
    "PollSignalDef",
    "ReadSafety",
    "SignalDef",
    "SignalPlacement",
    "StudioDynamicWatchProvider",
    "TelemetryDef",
    "TelemetryDefError",
    "TelemetryFrameDecoder",
    "ValueCodec",
    "VariantRule",
    "WireIdentitySpec",
    "canonical_watch_key",
    "channel_def_from_dict",
    "channel_def_to_spec",
    "codec_from_dict",
    "codec_to_dict",
    "compute_wire_crc16",
    "crc16_ccitt_false",
    "decode_watch_group_payload",
    "evaluate_scale_expression",
    "extract_bits",
    "load_dynamic_catalog",
    "load_telemetry_def",
    "pack_dynamic_groups",
    "provider_ecu_profiles",
    "provider_protocol_ids",
    "provider_transport_mode",
    "resolve_variant",
    "telemetry_def_channel_specs",
]
