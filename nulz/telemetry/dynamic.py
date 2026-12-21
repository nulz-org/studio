"""Layer 2: Universal Dynamic Fields (DynamicSignalCatalog and DynamicWatchProvider).

Separates what can be observed (``DynamicSignalCatalog``: RAM addresses, UDS DIDs,
KWP LIDs, OBD PIDs, or CAN slots paired with ``ChannelDef`` + ``ValueCodec``)
from how a transport subscribes to it (``DynamicWatchProvider``).

Unifies high-rate CAN Dynamic Watch (RAM group streams), UDS 0x2C DDDI, KWP
Dynamic LID, fast-poll RAM readers, and future ASAM XCP DAQ under one
toolkit-free contract.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import tomllib
from typing import Any, Literal, Mapping, Protocol, Sequence, runtime_checkable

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

DynamicBindingKind = Literal["ram", "did", "lid", "pid", "can_slot"]
ReadSafety = Literal["safe", "candidate", "restricted"]


def _parse_int(value: Any) -> int:
    if isinstance(value, str):
        return int(value.strip(), 0)
    return int(value)


@dataclass(frozen=True)
class DynamicBinding:
    """Transport-typed addressing descriptor for one dynamic signal."""

    kind: DynamicBindingKind
    address: int
    width: int = 1
    offset: int = 0
    signed: bool = False
    byte_order: ByteOrder = "big"
    bit_offset: int | None = None
    bit_length: int | None = None
    bit_numbering: BitNumbering = "msb0"

    def __post_init__(self) -> None:
        if self.kind not in ("ram", "did", "lid", "pid", "can_slot"):
            raise ValueError(f"unsupported DynamicBinding kind: {self.kind!r}")
        if self.width <= 0 or self.width > 8:
            raise ValueError(f"DynamicBinding width must be in 1..8, got {self.width}")
        if self.offset < 0:
            raise ValueError(f"DynamicBinding offset must be >= 0, got {self.offset}")

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "kind": self.kind,
            "address": f"0x{self.address:X}",
            "width": self.width,
            "signed": self.signed,
            "byte_order": self.byte_order,
        }
        if self.offset:
            out["offset"] = self.offset
        if self.bit_offset is not None and self.bit_length is not None:
            out["bit_offset"] = self.bit_offset
            out["bit_length"] = self.bit_length
            out["bit_numbering"] = self.bit_numbering
        return out


@dataclass(frozen=True)
class DynamicSignalDef:
    """One dynamically observable signal with full engineering codec."""

    channel: ChannelDef
    codec: ValueCodec
    binding: DynamicBinding
    read_safety: ReadSafety = "safe"
    origin: str = "ecu_ram"

    def __post_init__(self) -> None:
        if self.read_safety not in ("safe", "candidate", "restricted"):
            raise ValueError(
                f"DynamicSignalDef({self.channel.key!r}): invalid read_safety {self.read_safety!r}"
            )

    @property
    def key(self) -> str:
        return self.channel.key

    def decode_raw(self, raw: int) -> Any:
        return self.codec.decode(raw)

    def decode_bytes(self, payload: bytes | bytearray | memoryview, *, offset: int = 0) -> Any:
        eff_offset = int(offset) + self.binding.offset
        if eff_offset < 0 or eff_offset > len(payload):
            return None
        if self.binding.bit_offset is not None and self.binding.bit_length is not None:
            raw = extract_bits(
                payload[eff_offset:],
                bit_offset=self.binding.bit_offset,
                bit_length=self.binding.bit_length,
                byte_order=self.binding.byte_order,
                bit_numbering=self.binding.bit_numbering,
                signed=self.binding.signed,
            )
        else:
            raw = extract_bits(
                payload,
                offset=eff_offset,
                width=self.binding.width,
                byte_order=self.binding.byte_order,
                signed=self.binding.signed,
            )
        if raw is None:
            return None
        return self.codec.decode(raw)

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel.to_dict(),
            "codec": codec_to_dict(self.codec),
            "binding": self.binding.to_dict(),
            "read_safety": self.read_safety,
            "origin": self.origin,
        }


@dataclass(frozen=True)
class DynamicWatchPreset:
    """Named bundle of dynamic signal keys for one diagnostic/tuning workflow."""

    preset_id: str
    name: str
    signal_keys: tuple[str, ...]
    description: str = ""
    default_divider: int = 1


@dataclass(frozen=True)
class DynamicSignalCatalog:
    """Declarative catalog of dynamically watchable signals for one ECU family/layout."""

    catalog_id: str
    ecu_families: tuple[str, ...] = ()
    rom_ids: tuple[str, ...] = ()
    signals: tuple[DynamicSignalDef, ...] = ()
    presets: tuple[DynamicWatchPreset, ...] = ()
    _by_key: Mapping[str, DynamicSignalDef] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        by_key: dict[str, DynamicSignalDef] = {}
        for sig in self.signals:
            if sig.key in by_key:
                raise ValueError(f"duplicate dynamic signal key {sig.key!r} in {self.catalog_id!r}")
            by_key[sig.key] = sig
        object.__setattr__(self, "_by_key", by_key)

    def get(self, key: str) -> DynamicSignalDef | None:
        return self._by_key.get(key)

    def matches_identity(self, ecu_identity: Mapping[str, Any] | None) -> bool:
        if not self.rom_ids and not self.ecu_families:
            return True
        if not ecu_identity:
            return False
        if self.rom_ids:
            rom_id = str(ecu_identity.get("rom_id") or "").strip().lower()
            if not rom_id or rom_id not in {r.lower() for r in self.rom_ids}:
                return False
            return True
        fam = str(
            ecu_identity.get("ecu_family") or ecu_identity.get("layout") or ""
        ).strip().lower()
        return bool(fam and fam in {f.lower() for f in self.ecu_families})


@dataclass(frozen=True)
class DynamicWatchCapabilities:
    """Transport budget and constraints advertised by a ``DynamicWatchProvider``."""

    supported_binding_kinds: frozenset[str] = field(default_factory=lambda: frozenset({"ram"}))
    max_groups: int = 1
    max_bytes_per_group: int = 7
    max_slots_per_group: int | None = None
    max_signals: int | None = None
    allowed_widths: tuple[int, ...] = (1, 2, 4)
    allowed_dividers: tuple[int, ...] = (1,)
    base_rate_hz: float | None = None
    supports_live_reconfigure: bool = True
    requires_active_tx: bool = True
    address_alignment_required: bool = True
    address_range: tuple[int, int] | None = None


@dataclass(frozen=True)
class DynamicWatchPlan:
    """Validated group packing plan ready to apply to an ECU or preview in UI."""

    groups: tuple[tuple[DynamicSignalDef, ...], ...]
    divider: int = 1
    generation: int = 1
    bytes_used: int = 0
    bytes_capacity: int = 0
    estimated_rate_hz: float | None = None

    @property
    def signal_keys(self) -> tuple[str, ...]:
        return tuple(sig.key for grp in self.groups for sig in grp)


@dataclass(frozen=True)
class DynamicWatchStatus:
    """Live runtime status of a ``DynamicWatchProvider`` session."""

    active: bool = False
    confirmed: bool = False
    generation: int = 0
    group_count: int = 0
    signal_keys: tuple[str, ...] = ()
    effective_hz: float | None = None
    unknown_frames: int = 0
    last_error: str = ""


def pack_dynamic_groups(
    signals: Sequence[DynamicSignalDef],
    capabilities: DynamicWatchCapabilities,
    *,
    divider: int = 1,
    generation: int = 1,
) -> DynamicWatchPlan:
    """Deterministically pack ``signals`` into watch groups under ``capabilities``.

    Uses first-fit decreasing by width to minimize the number of sub-groups
    (maximizing per-signal refresh rate) while enforcing all transport budgets,
    alignment rules, and address ranges.
    """
    items = tuple(signals)
    if not items:
        raise ValueError("at least one dynamic signal is required")
    if capabilities.allowed_dividers and divider not in capabilities.allowed_dividers:
        raise ValueError(
            f"divider {divider} is not in allowed dividers {capabilities.allowed_dividers}"
        )
    if capabilities.max_signals is not None and len(items) > capabilities.max_signals:
        raise ValueError(
            f"selected {len(items)} signals exceeds max_signals={capabilities.max_signals}"
        )

    seen: set[str] = set()
    for sig in items:
        if sig.key in seen:
            raise ValueError(f"duplicate dynamic signal {sig.key!r}")
        seen.add(sig.key)
        b = sig.binding
        if b.kind not in capabilities.supported_binding_kinds:
            raise ValueError(
                f"{sig.key}: binding kind {b.kind!r} unsupported by provider "
                f"(allowed: {sorted(capabilities.supported_binding_kinds)})"
            )
        if capabilities.allowed_widths and b.width not in capabilities.allowed_widths:
            raise ValueError(
                f"{sig.key}: width {b.width} not in allowed widths {capabilities.allowed_widths}"
            )
        if b.kind == "ram":
            if capabilities.address_alignment_required and b.address % b.width != 0:
                raise ValueError(
                    f"{sig.key}: address 0x{b.address:08X} is not aligned to {b.width}"
                )
            if capabilities.address_range is not None:
                lo, hi = capabilities.address_range
                end_addr = b.address + b.width - 1
                if not (lo <= b.address and end_addr <= hi):
                    raise ValueError(
                        f"{sig.key}: address range 0x{b.address:08X}..0x{end_addr:08X} "
                        f"outside 0x{lo:08X}..0x{hi:08X}"
                    )

    ordered = sorted(items, key=lambda item: (-item.binding.width, item.key))
    groups: list[list[DynamicSignalDef]] = []
    used: list[int] = []
    for sig in ordered:
        placed = False
        for idx, grp in enumerate(groups):
            slot_ok = (
                capabilities.max_slots_per_group is None
                or len(grp) < capabilities.max_slots_per_group
            )
            if used[idx] + sig.binding.width <= capabilities.max_bytes_per_group and slot_ok:
                grp.append(sig)
                used[idx] += sig.binding.width
                placed = True
                break
        if not placed:
            if len(groups) >= capabilities.max_groups:
                raise ValueError(
                    f"selected signals exceed {capabilities.max_groups} groups x "
                    f"{capabilities.max_bytes_per_group} bytes"
                )
            groups.append([sig])
            used.append(sig.binding.width)

    bytes_used = sum(used)
    bytes_capacity = capabilities.max_groups * capabilities.max_bytes_per_group
    est_hz: float | None = None
    if capabilities.base_rate_hz is not None and groups:
        est_hz = float(capabilities.base_rate_hz) / float(divider * len(groups))

    return DynamicWatchPlan(
        groups=tuple(tuple(g) for g in groups),
        divider=int(divider),
        generation=int(generation),
        bytes_used=bytes_used,
        bytes_capacity=bytes_capacity,
        estimated_rate_hz=est_hz,
    )


def decode_watch_group_payload(
    group_signals: Sequence[DynamicSignalDef],
    payload: bytes | bytearray | memoryview,
    *,
    start_offset: int = 0,
    key_prefix: str = "watch:",
) -> dict[str, Any]:
    """Decode one packed watch payload sequentially using each signal's ``ValueCodec``."""
    out: dict[str, Any] = {}
    offset = int(start_offset)
    nbytes = len(payload)
    for sig in group_signals:
        width = sig.binding.width
        if offset + width > nbytes:
            break
        val = sig.decode_bytes(payload, offset=offset)
        out[f"{key_prefix}{sig.key}" if key_prefix else sig.key] = val
        offset += width
    return out


def load_dynamic_catalog(source: Mapping[str, Any] | Path | str) -> DynamicSignalCatalog:
    """Load a ``DynamicSignalCatalog`` from a dict, JSON file, or TOML file."""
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
        raise TypeError(f"unsupported catalog source: {type(source).__name__}")

    catalog_id = str(doc.get("catalog_id") or doc.get("layout") or "dynamic").strip()
    ecu_families = tuple(str(x).strip() for x in (doc.get("ecu_families") or ()) if str(x).strip())
    if not ecu_families and doc.get("layout"):
        ecu_families = (str(doc["layout"]).strip(),)
    rom_ids = tuple(str(x).strip() for x in (doc.get("rom_ids") or ()) if str(x).strip())

    signals: list[DynamicSignalDef] = []
    for entry in doc.get("signals", ()):
        if not isinstance(entry, Mapping):
            raise ValueError("each dynamic catalog signal entry must be a mapping")
        ch = channel_def_from_dict(entry["channel"])
        codec = codec_from_dict(entry.get("codec"))
        b_raw = entry["binding"]
        binding = DynamicBinding(
            kind=str(b_raw["kind"]).strip().lower(),  # type: ignore[arg-type]
            address=_parse_int(b_raw["address"]),
            width=int(b_raw.get("width", 1)),
            offset=int(b_raw.get("offset", 0)),
            signed=bool(b_raw.get("signed", False)),
            byte_order=str(b_raw.get("byte_order", "big")).strip().lower(),  # type: ignore[arg-type]
            bit_offset=None if b_raw.get("bit_offset") is None else int(b_raw["bit_offset"]),
            bit_length=None if b_raw.get("bit_length") is None else int(b_raw["bit_length"]),
            bit_numbering=str(b_raw.get("bit_numbering", "msb0")).strip().lower(),  # type: ignore[arg-type]
        )
        safety = str(entry.get("read_safety", "safe")).strip().lower()
        signals.append(
            DynamicSignalDef(
                channel=ch,
                codec=codec,
                binding=binding,
                read_safety=safety,  # type: ignore[arg-type]
                origin=str(entry.get("origin", "ecu_ram")).strip(),
            )
        )

    presets: list[DynamicWatchPreset] = []
    for p_raw in doc.get("presets", ()):
        if not isinstance(p_raw, Mapping):
            raise ValueError("each dynamic catalog preset entry must be a mapping")
        presets.append(
            DynamicWatchPreset(
                preset_id=str(p_raw["preset_id"]).strip(),
                name=str(p_raw.get("name") or p_raw["preset_id"]).strip(),
                signal_keys=tuple(str(k).strip() for k in p_raw.get("signal_keys", ()) if str(k).strip()),
                description=str(p_raw.get("description") or "").strip(),
                default_divider=int(p_raw.get("default_divider", 1)),
            )
        )

    return DynamicSignalCatalog(
        catalog_id=catalog_id,
        ecu_families=ecu_families,
        rom_ids=rom_ids,
        signals=tuple(signals),
        presets=tuple(presets),
    )


@runtime_checkable
class DynamicWatchProvider(Protocol):
    """SDK plugin protocol for dynamic telemetry subscriptions (Watch, DDDI, LID, DAQ)."""

    provider_id: str
    display_name: str

    def capabilities(self) -> DynamicWatchCapabilities:
        ...

    def catalog_for(
        self, ecu_identity: Mapping[str, Any] | None = None
    ) -> DynamicSignalCatalog | None:
        ...

    def plan(
        self, signals: Sequence[DynamicSignalDef], *, divider: int = 1
    ) -> DynamicWatchPlan:
        ...

    def apply(self, connection: Any, plan: DynamicWatchPlan) -> DynamicWatchStatus:
        ...

    def clear(self, connection: Any) -> DynamicWatchStatus:
        ...

    def status(self) -> DynamicWatchStatus:
        ...


class DynamicWatchRegistry:
    """Ordered registry of ``DynamicWatchProvider`` plugins."""

    def __init__(self, providers: Sequence[DynamicWatchProvider] = ()) -> None:
        self._providers: dict[str, DynamicWatchProvider] = {}
        self._order: list[str] = []
        for provider in providers:
            self.register(provider)

    def register(
        self, provider: DynamicWatchProvider, *, replace: bool = True
    ) -> None:
        pid = provider.provider_id.strip().lower()
        if not pid:
            raise ValueError("DynamicWatchProvider.provider_id cannot be empty")
        if pid in self._providers and not replace:
            raise ValueError(f"dynamic watch provider {pid!r} already registered")
        if pid not in self._providers:
            self._order.append(pid)
        self._providers[pid] = provider

    def unregister(self, provider_id: str) -> None:
        pid = provider_id.strip().lower()
        self._providers.pop(pid, None)
        if pid in self._order:
            self._order.remove(pid)

    def get(self, provider_id: str) -> DynamicWatchProvider | None:
        return self._providers.get(provider_id.strip().lower())

    def providers(self) -> tuple[DynamicWatchProvider, ...]:
        return tuple(
            self._providers[pid] for pid in self._order if pid in self._providers
        )

    def __len__(self) -> int:
        return len(self._providers)


__all__ = [
    "DynamicBinding",
    "DynamicBindingKind",
    "DynamicSignalCatalog",
    "DynamicSignalDef",
    "DynamicWatchCapabilities",
    "DynamicWatchPlan",
    "DynamicWatchPreset",
    "DynamicWatchProvider",
    "DynamicWatchRegistry",
    "DynamicWatchStatus",
    "ReadSafety",
    "decode_watch_group_payload",
    "load_dynamic_catalog",
    "pack_dynamic_groups",
]
