"""Layer 1: Declarative TelemetryDef v1 schema, wire identity, variants, and decoder.

Provides a single toolkit-free runtime engine for static 11/29-bit CAN frames
(including multiplexed frames and bit-packed signals), diagnostic poll signals,
platform/ROM variant overrides, wire-layout CRC verification, and declarative
derived channels compiled over ``nulz.virtuals.DerivedEngine``.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import json
import math
from pathlib import Path
import tomllib
from typing import Any, Mapping, Sequence

from nulz.channels import ChannelCatalog, ChannelSpec
from nulz.telemetry.codecs import (
    BitNumbering,
    ByteOrder,
    ChannelDef,
    ValueCodec,
    channel_def_from_dict,
    codec_from_dict,
    codec_to_dict,
    extract_bits,
)
from nulz.telemetry.dynamic import DynamicBinding
from nulz.virtuals import DerivedEngine

TELEMETRY_DEF_SCHEMA = "nulz.telemetry.v1"


class TelemetryDefError(ValueError):
    """Raised when a TelemetryDef v1 document is malformed or violates invariants."""


def _parse_int(value: Any) -> int:
    if isinstance(value, str):
        return int(value.strip(), 0)
    return int(value)


def crc16_ccitt_false(data: bytes | bytearray | memoryview) -> int:
    """Compute CRC-16/CCITT-FALSE (poly 0x1021, init 0xFFFF)."""
    value = 0xFFFF
    for byte in bytes(data):
        value ^= byte << 8
        for _ in range(8):
            value = (
                ((value << 1) ^ 0x1021) & 0xFFFF
                if value & 0x8000
                else (value << 1) & 0xFFFF
            )
    return value


@dataclass(frozen=True)
class SignalPlacement:
    """Wire bit/byte placement of one signal inside a CAN frame payload."""

    offset: int | None = None
    width: int | None = None
    bit_offset: int | None = None
    bit_length: int | None = None
    byte_order: ByteOrder = "big"
    bit_numbering: BitNumbering = "msb0"
    signed: bool = False

    def __post_init__(self) -> None:
        if self.byte_order not in ("big", "little"):
            raise TelemetryDefError(f"invalid byte_order: {self.byte_order!r}")
        has_any_byte = self.offset is not None or self.width is not None
        has_any_bit = self.bit_offset is not None or self.bit_length is not None
        if has_any_byte and has_any_bit:
            raise TelemetryDefError(
                "SignalPlacement must specify either (offset, width) or (bit_offset, bit_length), not both"
            )
        if has_any_byte:
            if self.offset is None or self.width is None:
                raise TelemetryDefError("SignalPlacement requires both offset and width")
            if self.offset < 0 or self.width <= 0 or self.width > 8:
                raise TelemetryDefError(
                    f"invalid byte placement offset={self.offset} width={self.width}"
                )
        elif has_any_bit:
            if self.bit_offset is None or self.bit_length is None:
                raise TelemetryDefError("SignalPlacement requires both bit_offset and bit_length")
            if self.bit_offset < 0 or self.bit_length <= 0 or self.bit_length > 64:
                raise TelemetryDefError(
                    f"invalid bit placement bit_offset={self.bit_offset} bit_length={self.bit_length}"
                )
            if self.bit_numbering == "msb0" and self.byte_order != "big":
                raise TelemetryDefError("SignalPlacement bit_numbering='msb0' requires byte_order='big'")
            if self.bit_numbering == "lsb0" and self.byte_order != "little":
                raise TelemetryDefError("SignalPlacement bit_numbering='lsb0' requires byte_order='little'")
            if self.bit_numbering == "dbc_motorola" and self.byte_order != "big":
                raise TelemetryDefError("SignalPlacement bit_numbering='dbc_motorola' requires byte_order='big'")
        else:
            raise TelemetryDefError(
                "SignalPlacement requires either (offset, width) or (bit_offset, bit_length)"
            )

    def extract(self, data: bytes | bytearray | memoryview) -> int | None:
        return extract_bits(
            data,
            offset=self.offset,
            width=self.width,
            bit_offset=self.bit_offset,
            bit_length=self.bit_length,
            byte_order=self.byte_order,
            bit_numbering=self.bit_numbering,
            signed=self.signed,
        )


@dataclass(frozen=True)
class SignalDef:
    """One decoded signal inside a CAN frame."""

    key: str
    placement: SignalPlacement
    codec: ValueCodec
    channel: ChannelDef
    dlc_min: int | None = None
    mux_value: int | None = None
    raw_name: str = ""

    def decode(self, payload: bytes | bytearray | memoryview) -> Any:
        if self.dlc_min is not None and len(payload) < self.dlc_min:
            return _SKIP_SIGNAL
        raw = self.placement.extract(payload)
        if raw is None:
            return _SKIP_SIGNAL
        return self.codec.decode(raw)


_SKIP_SIGNAL = object()


@dataclass(frozen=True)
class MuxSelectorDef:
    """Multiplexer selector field inside a multiplexed CAN frame."""

    placement: SignalPlacement


@dataclass(frozen=True)
class FrameDef:
    """One CAN message definition (absolute or relative to ``base_can_id``)."""

    frame_id: str
    group: str = "default"
    can_id: int | None = None
    can_id_offset: int | None = None
    is_extended_id: bool = False
    dlc_min: int = 0
    dlc_exact: int | None = None
    rate_div: int | None = None
    phase: int | None = None
    mux_selector: MuxSelectorDef | None = None
    signals: tuple[SignalDef, ...] = ()

    def __post_init__(self) -> None:
        if self.can_id is None and self.can_id_offset is None:
            raise TelemetryDefError(
                f"FrameDef({self.frame_id!r}) requires either can_id or can_id_offset"
            )
        if self.can_id is not None:
            max_id = 0x1FFFFFFF if self.is_extended_id else 0x7FF
            if not (0 <= self.can_id <= max_id):
                raise TelemetryDefError(
                    f"FrameDef({self.frame_id!r}) can_id 0x{self.can_id:X} out of range 0..0x{max_id:X}"
                )

    def resolved_can_id(self, base_can_id: int) -> int:
        if self.can_id is not None:
            return self.can_id
        return base_can_id + int(self.can_id_offset or 0)


@dataclass(frozen=True)
class PollSignalDef:
    """One diagnostic/pollable signal using the same ChannelDef + ValueCodec."""

    key: str
    protocol: str
    binding: DynamicBinding
    codec: ValueCodec
    channel: ChannelDef


@dataclass(frozen=True)
class DerivedChannelDef:
    """One declarative derived channel evaluated over canonical telemetry keys."""

    key: str
    formula: str
    channel: ChannelDef


@dataclass(frozen=True)
class VariantRule:
    """Conditional override applied when ECU/vehicle context matches ``match``."""

    variant_id: str
    match: Mapping[str, tuple[str, ...]]
    signal_overrides: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    derived_overrides: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)

    def matches(self, context: Mapping[str, Any] | None) -> bool:
        if not context:
            return False
        for field_name, allowed in self.match.items():
            raw = context.get(field_name)
            if raw is None:
                return False
            actual = str(raw).strip().lower()
            if actual not in {a.lower() for a in allowed}:
                return False
        return True


@dataclass(frozen=True)
class WireIdentitySpec:
    """Strict scope of wire layout fields contributing to firmware schema CRC."""

    algorithm: str = "crc16_ccitt_false"
    protocol_version: int = 1
    expected_crc16: int | None = None
    frame_group: str = "ecu_stream"
    version_key: str = "protocol_version"
    crc_key: str = "schema_crc16"


@dataclass(frozen=True)
class ControlSpec:
    """Declarative CAN stream control contract (start/stop/autostart/etc.)."""

    can_id_offset: int = 0x0F
    dlc: int = 8
    commands: Mapping[str, bytes] = field(default_factory=dict)
    opcodes: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class TelemetryDef:
    """Versioned declarative telemetry definition (``nulz.telemetry.v1``)."""

    schema: str = TELEMETRY_DEF_SCHEMA
    def_id: str = "custom"
    display_name: str = ""
    transport: str = "can"
    byte_order: ByteOrder = "big"
    base_can_id: int = 0x6F0
    wire_identity: WireIdentitySpec | None = None
    control: ControlSpec | None = None
    frames: tuple[FrameDef, ...] = ()
    poll_signals: tuple[PollSignalDef, ...] = ()
    variants: tuple[VariantRule, ...] = ()
    derived: tuple[DerivedChannelDef, ...] = ()

    def all_channel_defs(self) -> tuple[ChannelDef, ...]:
        out: list[ChannelDef] = []
        seen: set[str] = set()
        for frame in self.frames:
            for sig in frame.signals:
                if sig.key not in seen:
                    seen.add(sig.key)
                    out.append(sig.channel)
        for poll in self.poll_signals:
            if poll.key not in seen:
                seen.add(poll.key)
                out.append(poll.channel)
        for drv in self.derived:
            if drv.key not in seen:
                seen.add(drv.key)
                out.append(drv.channel)
        return tuple(out)

    def channel_specs(self, *, source: str = "telemetry") -> tuple[ChannelSpec, ...]:
        raw_names: dict[str, str] = {}
        for frame in self.frames:
            for sig in frame.signals:
                if sig.raw_name and sig.key not in raw_names:
                    raw_names[sig.key] = sig.raw_name
        return tuple(
            ch.to_channel_spec(source=source, raw_name=raw_names.get(ch.key, ch.key))
            for ch in self.all_channel_defs()
        )


def compute_wire_crc16(tdef: TelemetryDef) -> int:
    """Compute canonical wire-layout CRC-16 scoped strictly to ``wire_identity``.

    Matches the ECU wire-identity contract: covers only ``protocol_version``,
    the scheduled frames of ``wire_identity.frame_group`` (``frame``,
    ``rate_div``, ``phase``), and their byte-aligned fields (``frame``,
    ``offset``, ``width``, ``signed``). Derived channels, stock CAN frames,
    variants, descriptions, and codecs never affect the CRC.
    """
    wi = tdef.wire_identity
    if wi is None:
        raise TelemetryDefError(f"TelemetryDef({tdef.def_id!r}) has no wire_identity block")
    if wi.algorithm != "crc16_ccitt_false":
        raise TelemetryDefError(f"unsupported wire_identity algorithm: {wi.algorithm!r}")

    wire_frames: list[dict[str, Any]] = []
    wire_fields: list[dict[str, Any]] = []
    for f in tdef.frames:
        if f.group != wi.frame_group:
            continue
        if f.can_id_offset is None:
            raise TelemetryDefError(
                f"wire_identity frame {f.frame_id!r} must specify integer can_id_offset"
            )
        fidx = int(f.can_id_offset)
        wire_frames.append(
            {
                "frame": fidx,
                "rate_div": int(f.rate_div if f.rate_div is not None else 1),
                "phase": int(f.phase if f.phase is not None else 0),
            }
        )
        for sig in f.signals:
            p = sig.placement
            if p.offset is None or p.width is None:
                raise TelemetryDefError(
                    f"wire_identity signal {sig.key!r} must use byte offset and width"
                )
            wire_fields.append(
                {
                    "frame": fidx,
                    "offset": int(p.offset),
                    "width": int(p.width),
                    "signed": bool(p.signed),
                }
            )

    canonical = {
        "protocol_version": int(wi.protocol_version),
        "frames": sorted(wire_frames, key=lambda r: r["frame"]),
        "fields": sorted(wire_fields, key=lambda r: (r["frame"], r["offset"])),
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return crc16_ccitt_false(encoded)


def _merge_override(target: dict[str, Any], incoming: Mapping[str, Any]) -> None:
    for k, v in incoming.items():
        if k == "channel" and isinstance(v, Mapping) and isinstance(target.get("channel"), Mapping):
            merged_ch = dict(target["channel"])
            merged_ch.update(v)
            target["channel"] = merged_ch
        else:
            target[k] = v


def _validate_telemetry_def(tdef: TelemetryDef) -> None:
    if tdef.wire_identity is not None and tdef.wire_identity.expected_crc16 is not None:
        actual_crc = compute_wire_crc16(tdef)
        if actual_crc != tdef.wire_identity.expected_crc16:
            raise TelemetryDefError(
                f"wire_identity CRC mismatch for {tdef.def_id!r}: "
                f"computed 0x{actual_crc:04X}, expected 0x{tdef.wire_identity.expected_crc16:04X}"
            )
    base_keys: set[str] = set()
    base_specs: list[ChannelSpec] = []
    for frame in tdef.frames:
        for sig in frame.signals:
            if sig.key not in base_keys:
                base_keys.add(sig.key)
                base_specs.append(sig.channel.to_channel_spec(source="telemetry", raw_name=sig.raw_name))
    for poll in tdef.poll_signals:
        if poll.key not in base_keys:
            base_keys.add(poll.key)
            base_specs.append(poll.channel.to_channel_spec(source="poll"))
    seen_derived: set[str] = set()
    for drv in tdef.derived:
        if drv.key in base_keys:
            raise TelemetryDefError(
                f"derived channel {drv.key!r} collides with a wire/poll signal key in {tdef.def_id!r}"
            )
        if drv.key in seen_derived:
            raise TelemetryDefError(
                f"duplicate derived channel key {drv.key!r} in {tdef.def_id!r}"
            )
        seen_derived.add(drv.key)
    if tdef.derived:
        engine = DerivedEngine(
            ChannelCatalog(base_specs),
            [(d.channel.to_channel_spec(source="derived"), d.formula) for d in tdef.derived],
        )
        if engine.errors:
            details = "; ".join(f"{k}: {msg}" for k, msg in sorted(engine.errors.items()))
            raise TelemetryDefError(
                f"invalid derived channel formula(s) in {tdef.def_id!r}: {details}"
            )


def _apply_signal_override(sig: SignalDef, override: Mapping[str, Any]) -> SignalDef:
    codec = codec_from_dict(override["codec"]) if "codec" in override else sig.codec
    channel = sig.channel
    if "channel" in override and isinstance(override["channel"], Mapping):
        merged = channel.to_dict()
        merged.update(override["channel"])
        channel = channel_def_from_dict(merged, key=sig.key)
    placement = sig.placement
    if any(k in override for k in ("offset", "width", "bit_offset", "bit_length", "byte_order", "bit_numbering", "signed")):
        use_byte = "offset" in override or "width" in override
        use_bit = "bit_offset" in override or "bit_length" in override
        placement = SignalPlacement(
            offset=override.get("offset", None if use_bit else placement.offset),
            width=override.get("width", None if use_bit else placement.width),
            bit_offset=override.get("bit_offset", None if use_byte else placement.bit_offset),
            bit_length=override.get("bit_length", None if use_byte else placement.bit_length),
            byte_order=override.get("byte_order", placement.byte_order),
            bit_numbering=override.get("bit_numbering", placement.bit_numbering),
            signed=bool(override.get("signed", placement.signed)),
        )
    return replace(sig, placement=placement, codec=codec, channel=channel)


def resolve_variant(
    tdef: TelemetryDef,
    context: Mapping[str, Any] | None,
) -> TelemetryDef:
    """Return a copy of ``tdef`` with all matching ``variants`` applied in order."""
    if not context or not tdef.variants:
        return tdef
    matched = [v for v in tdef.variants if v.matches(context)]
    if not matched:
        return tdef

    sig_overrides: dict[str, dict[str, Any]] = {}
    drv_overrides: dict[str, dict[str, Any]] = {}
    for rule in matched:
        for key, ov in rule.signal_overrides.items():
            _merge_override(sig_overrides.setdefault(key, {}), ov)
        for key, ov in rule.derived_overrides.items():
            _merge_override(drv_overrides.setdefault(key, {}), ov)

    new_frames: list[FrameDef] = []
    for frame in tdef.frames:
        new_sigs = tuple(
            _apply_signal_override(sig, sig_overrides[sig.key])
            if sig.key in sig_overrides
            else sig
            for sig in frame.signals
        )
        new_frames.append(replace(frame, signals=new_sigs))

    new_derived: list[DerivedChannelDef] = []
    for drv in tdef.derived:
        if drv.key in drv_overrides:
            ov = drv_overrides[drv.key]
            formula = str(ov.get("formula", drv.formula))
            channel = drv.channel
            if "channel" in ov and isinstance(ov["channel"], Mapping):
                merged = channel.to_dict()
                merged.update(ov["channel"])
                channel = channel_def_from_dict(merged, key=drv.key)
            new_derived.append(DerivedChannelDef(key=drv.key, formula=formula, channel=channel))
        else:
            new_derived.append(drv)

    resolved = replace(tdef, frames=tuple(new_frames), derived=tuple(new_derived))
    _validate_telemetry_def(resolved)
    return resolved


def _parse_placement(raw: Mapping[str, Any], default_order: ByteOrder) -> SignalPlacement:
    byte_order = str(raw.get("byte_order", default_order)).strip().lower()
    bit_numbering = str(raw.get("bit_numbering", "msb0" if byte_order == "big" else "lsb0")).strip().lower()
    return SignalPlacement(
        offset=None if raw.get("offset") is None else int(raw["offset"]),
        width=None if raw.get("width") is None else int(raw["width"]),
        bit_offset=None if raw.get("bit_offset") is None else int(raw["bit_offset"]),
        bit_length=None if raw.get("bit_length") is None else int(raw["bit_length"]),
        byte_order=byte_order,  # type: ignore[arg-type]
        bit_numbering=bit_numbering,  # type: ignore[arg-type]
        signed=bool(raw.get("signed", False)),
    )


def load_telemetry_def(source: Mapping[str, Any] | Path | str) -> TelemetryDef:
    """Parse and validate a ``nulz.telemetry.v1`` document from dict, JSON, or TOML."""
    if isinstance(source, (Path, str)):
        path = Path(source)
        raw_bytes = path.read_bytes()
        if path.suffix.lower() == ".toml":
            doc: Mapping[str, Any] = tomllib.loads(raw_bytes.decode("utf-8"))
        else:
            doc = json.loads(raw_bytes.decode("utf-8"))
    elif isinstance(source, Mapping):
        doc = source
    else:
        raise TelemetryDefError(f"unsupported TelemetryDef source: {type(source).__name__}")

    schema = str(doc.get("schema") or "").strip()
    if schema != TELEMETRY_DEF_SCHEMA:
        raise TelemetryDefError(
            f"unsupported telemetry schema {schema!r}; expected {TELEMETRY_DEF_SCHEMA!r}"
        )

    def_id = str(doc.get("id") or "custom").strip()
    display_name = str(doc.get("display_name") or def_id).strip()
    transport = str(doc.get("transport") or "can").strip().lower()
    default_order: ByteOrder = str(doc.get("byte_order") or "big").strip().lower()  # type: ignore[assignment]
    if default_order not in ("big", "little"):
        raise TelemetryDefError(f"invalid byte_order: {default_order!r}")
    base_can_id = _parse_int(doc["base_can_id"]) if "base_can_id" in doc else 0x6F0

    wi_raw = doc.get("wire_identity")
    wire_identity: WireIdentitySpec | None = None
    if isinstance(wi_raw, Mapping):
        exp_crc = wi_raw.get("expected_crc16")
        wire_identity = WireIdentitySpec(
            algorithm=str(wi_raw.get("algorithm", "crc16_ccitt_false")).strip().lower(),
            protocol_version=int(wi_raw.get("protocol_version", 1)),
            expected_crc16=None if exp_crc is None else _parse_int(exp_crc),
            frame_group=str(wi_raw.get("frame_group", "ecu_stream")).strip(),
            version_key=str(wi_raw.get("version_key", "protocol_version")).strip(),
            crc_key=str(wi_raw.get("crc_key", "schema_crc16")).strip(),
        )

    ctrl_raw = doc.get("control")
    control: ControlSpec | None = None
    if isinstance(ctrl_raw, Mapping):
        cmds: dict[str, bytes] = {}
        for name, hex_str in (ctrl_raw.get("commands") or {}).items():
            cmds[str(name).strip().lower()] = bytes.fromhex(str(hex_str))
        opcodes: dict[str, int] = {}
        for name, code in (ctrl_raw.get("opcodes") or {}).items():
            opcodes[str(name).strip().lower()] = _parse_int(code)
        control = ControlSpec(
            can_id_offset=_parse_int(ctrl_raw.get("can_id_offset", 0x0F)),
            dlc=int(ctrl_raw.get("dlc", 8)),
            commands=cmds,
            opcodes=opcodes,
        )

    frames: list[FrameDef] = []
    for f_raw in doc.get("frames", ()):
        if not isinstance(f_raw, Mapping):
            raise TelemetryDefError("each entry in 'frames' must be a mapping")
        if "id" not in f_raw:
            raise TelemetryDefError("frame entry is missing required field 'id'")
        f_order: ByteOrder = str(f_raw.get("byte_order", default_order)).strip().lower()  # type: ignore[assignment]
        mux_sel: MuxSelectorDef | None = None
        if isinstance(f_raw.get("mux"), Mapping):
            mux_sel = MuxSelectorDef(placement=_parse_placement(f_raw["mux"], f_order))
        sigs: list[SignalDef] = []
        for s_raw in f_raw.get("signals", ()):
            if not isinstance(s_raw, Mapping):
                raise TelemetryDefError(f"frame {f_raw['id']!r}: each signal entry must be a mapping")
            if "key" not in s_raw:
                raise TelemetryDefError(f"frame {f_raw['id']!r}: signal entry is missing required field 'key'")
            key = str(s_raw["key"]).strip()
            placement = _parse_placement(s_raw, f_order)
            try:
                codec = codec_from_dict(s_raw.get("codec"))
            except (KeyError, ValueError, TypeError) as exc:
                raise TelemetryDefError(f"signal {key!r}: invalid codec: {exc}") from exc
            ch_raw = dict(s_raw.get("channel") or {})
            if "kind" not in ch_raw:
                if codec.kind in ("enum", "bitmask", "packed"):
                    ch_raw["kind"] = codec.kind
                else:
                    ch_raw["kind"] = "numeric"
            try:
                channel = channel_def_from_dict(ch_raw, key=key)
            except (KeyError, ValueError, TypeError) as exc:
                raise TelemetryDefError(f"signal {key!r}: invalid channel: {exc}") from exc
            sigs.append(
                SignalDef(
                    key=key,
                    placement=placement,
                    codec=codec,
                    channel=channel,
                    dlc_min=None if s_raw.get("dlc_min") is None else int(s_raw["dlc_min"]),
                    mux_value=None if s_raw.get("mux_value") is None else _parse_int(s_raw["mux_value"]),
                    raw_name=str(s_raw.get("raw_name") or "").strip(),
                )
            )
        frames.append(
            FrameDef(
                frame_id=str(f_raw["id"]).strip(),
                group=str(f_raw.get("group", "default")).strip(),
                can_id=None if f_raw.get("can_id") is None else _parse_int(f_raw["can_id"]),
                can_id_offset=None if f_raw.get("can_id_offset") is None else _parse_int(f_raw["can_id_offset"]),
                is_extended_id=bool(f_raw.get("is_extended_id", False)),
                dlc_min=int(f_raw.get("dlc_min", 0)),
                dlc_exact=None if f_raw.get("dlc_exact") is None else int(f_raw["dlc_exact"]),
                rate_div=None if f_raw.get("rate_div") is None else int(f_raw["rate_div"]),
                phase=None if f_raw.get("phase") is None else int(f_raw["phase"]),
                mux_selector=mux_sel,
                signals=tuple(sigs),
            )
        )

    poll_signals: list[PollSignalDef] = []
    for p_raw in doc.get("poll_signals", ()):
        if not isinstance(p_raw, Mapping):
            raise TelemetryDefError("each entry in 'poll_signals' must be a mapping")
        if "key" not in p_raw or "binding" not in p_raw:
            raise TelemetryDefError("poll_signal entry requires 'key' and 'binding'")
        key = str(p_raw["key"]).strip()
        b_raw = p_raw["binding"]
        try:
            binding = DynamicBinding(
                kind=str(b_raw["kind"]).strip().lower(),  # type: ignore[arg-type]
                address=_parse_int(b_raw["address"]),
                width=int(b_raw.get("width", 1)),
                offset=int(b_raw.get("offset", 0)),
                signed=bool(b_raw.get("signed", False)),
                byte_order=str(b_raw.get("byte_order", default_order)).strip().lower(),  # type: ignore[arg-type]
                bit_offset=None if b_raw.get("bit_offset") is None else int(b_raw["bit_offset"]),
                bit_length=None if b_raw.get("bit_length") is None else int(b_raw["bit_length"]),
                bit_numbering=str(b_raw.get("bit_numbering", "msb0")).strip().lower(),  # type: ignore[arg-type]
            )
            codec = codec_from_dict(p_raw.get("codec"))
            channel = channel_def_from_dict(p_raw.get("channel") or {}, key=key)
        except (KeyError, ValueError, TypeError) as exc:
            raise TelemetryDefError(f"poll_signal {key!r}: {exc}") from exc
        poll_signals.append(
            PollSignalDef(
                key=key,
                protocol=str(p_raw.get("protocol") or "uds").strip().lower(),
                binding=binding,
                codec=codec,
                channel=channel,
            )
        )

    variants: list[VariantRule] = []
    for v_raw in doc.get("variants", ()):
        if not isinstance(v_raw, Mapping):
            raise TelemetryDefError("each entry in 'variants' must be a mapping")
        if "id" not in v_raw:
            raise TelemetryDefError("variant entry is missing required field 'id'")
        match_raw = v_raw.get("match") or {}
        match_norm: dict[str, tuple[str, ...]] = {}
        for k, vals in match_raw.items():
            if isinstance(vals, str):
                match_norm[str(k)] = (vals,)
            else:
                match_norm[str(k)] = tuple(str(x) for x in vals)
        ov_raw = v_raw.get("overrides") or {}
        variants.append(
            VariantRule(
                variant_id=str(v_raw["id"]).strip(),
                match=match_norm,
                signal_overrides=dict(ov_raw.get("signals") or {}),
                derived_overrides=dict(ov_raw.get("derived") or {}),
            )
        )

    derived: list[DerivedChannelDef] = []
    for d_raw in doc.get("derived", ()):
        if not isinstance(d_raw, Mapping):
            raise TelemetryDefError("each entry in 'derived' must be a mapping")
        if "key" not in d_raw or "formula" not in d_raw:
            raise TelemetryDefError("derived entry requires 'key' and 'formula'")
        key = str(d_raw["key"]).strip()
        try:
            channel = channel_def_from_dict(d_raw.get("channel") or {}, key=key)
        except (KeyError, ValueError, TypeError) as exc:
            raise TelemetryDefError(f"derived channel {key!r}: invalid channel: {exc}") from exc
        derived.append(
            DerivedChannelDef(
                key=key,
                formula=str(d_raw["formula"]),
                channel=channel,
            )
        )

    tdef = TelemetryDef(
        schema=schema,
        def_id=def_id,
        display_name=display_name,
        transport=transport,
        byte_order=default_order,
        base_can_id=base_can_id,
        wire_identity=wire_identity,
        control=control,
        frames=tuple(frames),
        poll_signals=tuple(poll_signals),
        variants=tuple(variants),
        derived=tuple(derived),
    )

    _validate_telemetry_def(tdef)
    return tdef


class TelemetryFrameDecoder:
    """Universal ``CanFrameDecoderProvider`` driven strictly by a ``TelemetryDef`` v1."""

    def __init__(
        self,
        telemetry_def: TelemetryDef,
        *,
        base_can_id: int | None = None,
        variant_context: Mapping[str, Any] | None = None,
        priority: int = 50,
    ) -> None:
        resolved = resolve_variant(telemetry_def, variant_context)
        self.telemetry_def = resolved
        self.decoder_id: str = resolved.def_id
        self.display_name: str = resolved.display_name or resolved.def_id
        self.priority: int = int(priority)
        self.base_can_id: int = (
            int(resolved.base_can_id if base_can_id is None else base_can_id) & 0x1FFFFFFF
        )

        # Build fast lookup maps keyed by (can_id, is_extended_id).
        by_id: dict[tuple[int, bool], list[FrameDef]] = {}
        for f in resolved.frames:
            cid = f.resolved_can_id(self.base_can_id)
            by_id.setdefault((cid, f.is_extended_id), []).append(f)
        self._frames_by_id: dict[tuple[int, bool], tuple[FrameDef, ...]] = {
            k: tuple(v) for k, v in by_id.items()
        }
        self._supported_std_ids: frozenset[int] = frozenset(
            cid for (cid, ext) in self._frames_by_id if not ext
        )

        # Compile declarative derived channels over a shared DerivedEngine.
        base_specs = tuple(
            [
                sig.channel.to_channel_spec(source="telemetry", raw_name=sig.raw_name)
                for f in resolved.frames
                for sig in f.signals
            ]
            + [poll.channel.to_channel_spec(source="poll") for poll in resolved.poll_signals]
        )
        base_catalog = ChannelCatalog(base_specs)
        self._derived_engine = DerivedEngine(
            base_catalog,
            [(d.channel.to_channel_spec(source="derived"), d.formula) for d in resolved.derived],
        )

        # Runtime state
        self._latest_values: dict[str, Any] = {}
        self._expected_identity: tuple[int, int] | None = None
        if resolved.wire_identity is not None and resolved.wire_identity.expected_crc16 is not None:
            self._expected_identity = (
                resolved.wire_identity.protocol_version,
                resolved.wire_identity.expected_crc16,
            )
        self._reported_version: int | None = None
        self._reported_crc16: int | None = None
        self._schema_verified: bool = False

    @property
    def expected_identity(self) -> tuple[int, int] | None:
        return self._expected_identity

    @property
    def reported_identity(self) -> tuple[int, int] | None:
        if self._reported_version is None or self._reported_crc16 is None:
            return None
        return (self._reported_version, self._reported_crc16)

    @property
    def schema_verified(self) -> bool:
        return self._schema_verified

    @property
    def derived_errors(self) -> Mapping[str, str]:
        return self._derived_engine.errors

    def channel_specs(self) -> tuple[ChannelSpec, ...]:
        return self.telemetry_def.channel_specs()

    def supported_can_ids(self) -> frozenset[int]:
        return self._supported_std_ids

    def can_handle_frame(self, can_id: int, *, is_extended_id: bool = False) -> bool:
        return (can_id, bool(is_extended_id)) in self._frames_by_id

    def reset(self) -> None:
        self._latest_values.clear()
        self._derived_engine.reset()
        self._reported_version = None
        self._reported_crc16 = None
        self._schema_verified = False

    def decode_frame(
        self,
        can_id: int,
        data: bytes,
        *,
        is_extended_id: bool = False,
        timestamp: float = 0.0,
    ) -> Mapping[str, Any] | None:
        frames = self._frames_by_id.get((can_id, bool(is_extended_id)))
        if not frames:
            return None
        payload = bytes(data)
        nbytes = len(payload)
        decoded: dict[str, Any] = {}

        for frame in frames:
            if frame.dlc_exact is not None and nbytes != frame.dlc_exact:
                continue
            if nbytes < frame.dlc_min:
                continue
            mux_val: int | None = None
            if frame.mux_selector is not None:
                mux_val = frame.mux_selector.placement.extract(payload)
            for sig in frame.signals:
                if sig.mux_value is not None and mux_val != sig.mux_value:
                    continue
                val = sig.decode(payload)
                if val is _SKIP_SIGNAL:
                    continue
                decoded[sig.key] = val

        if not decoded:
            return None

        # Wire-identity verification (if declared)
        wi = self.telemetry_def.wire_identity
        if wi is not None:
            if wi.version_key in decoded and isinstance(decoded[wi.version_key], (int, float)):
                self._reported_version = int(decoded[wi.version_key])
            if wi.crc_key in decoded and isinstance(decoded[wi.crc_key], (int, float)):
                self._reported_crc16 = int(decoded[wi.crc_key])
            if (
                self._expected_identity is not None
                and self._reported_version is not None
                and self._reported_crc16 is not None
            ):
                self._schema_verified = (
                    (self._reported_version, self._reported_crc16) == self._expected_identity
                )

        # Update latest snapshot cache; clear stale values when a wire signal becomes invalid (None).
        for k, v in decoded.items():
            if v is None:
                self._latest_values.pop(k, None)
            else:
                self._latest_values[k] = v

        # Evaluate declarative derived channels in topological DAG order.
        if self.telemetry_def.derived:
            ts_raw = float(timestamp) if timestamp is not None else None
            ts = ts_raw if (ts_raw is not None and math.isfinite(ts_raw)) else None
            derived_vals = self._derived_engine.evaluate_all(
                self._latest_values,
                timestamp=ts,
                changed_keys=decoded.keys(),
            )
            for k, v in derived_vals.items():
                if v is None:
                    if k in self._latest_values:
                        self._latest_values.pop(k, None)
                        decoded[k] = None
                else:
                    decoded[k] = v
                    self._latest_values[k] = v

        return decoded

    def start_stream(self, connection: Any, **options: Any) -> bool:
        del options
        ctrl = self.telemetry_def.control
        if ctrl is None or "start" not in ctrl.commands or not hasattr(connection, "send_frame"):
            return False
        connection.send_frame(self.base_can_id + ctrl.can_id_offset, ctrl.commands["start"])
        return True

    def stop_stream(self, connection: Any) -> None:
        ctrl = self.telemetry_def.control
        if ctrl is not None and "stop" in ctrl.commands and hasattr(connection, "send_frame"):
            connection.send_frame(self.base_can_id + ctrl.can_id_offset, ctrl.commands["stop"])

    def handle_control(self, command: str, payload: Any = None) -> bytes | None:
        del payload
        ctrl = self.telemetry_def.control
        if ctrl is None:
            return None
        return ctrl.commands.get(str(command or "").strip().lower())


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
