"""Internal vehicle metadata and decoded factory-config models for ``rom_builder``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from nulz_studio_sdk._rom_builder_errors import (
    _EMPTY_MAPPING,
    _freeze_mapping,
    _require_non_empty_str,
    _validate_bool,
    _validate_non_negative_int,
    _validate_str,
)
from nulz_studio_sdk.rom_supersession import rom_ids_compatible

if TYPE_CHECKING:
    from nulz_studio_sdk._rom_builder_models import RomBuilderInspection

_VEHICLE_STR_FIELDS: tuple[str, ...] = (
    "make",
    "model",
    "submodel",
    "trim",
    "year",
    "market",
    "family",
    "engine",
    "transmission",
    "drivetrain",
    "mcu",
    "case_id",
    "ecu_id",
)

_AFFIRMATIVE_FLAG_VALUES: frozenset[str] = frozenset(
    {"yes", "true", "on", "enabled", "present", "active"}
)


def _extract_str_attr(obj: object, *names: str) -> str:
    for name in names:
        raw: object = getattr(obj, name, None)
        if isinstance(raw, str):
            cleaned = raw.strip()
            if cleaned:
                return cleaned
    return ""


def _rom_id_matches(base_rid: object, expected_id: str) -> bool:
    """Return True iff ``base_rid`` declares a non-empty xmlid or ecu_id matching expected_id."""
    target = expected_id.strip()
    if not target:
        return False
    candidates = (
        _extract_str_attr(base_rid, "xmlid"),
        _extract_str_attr(base_rid, "ecu_id"),
    )
    return any(cand and rom_ids_compatible(cand, target) for cand in candidates)


def _neutral_hardware_fallback(fallback: RomVehicleMetadata | None) -> RomVehicleMetadata | None:
    """Restrict fallback to hardware IDs when the plugin already provided vehicle identity."""
    if fallback is None:
        return None
    neutral = RomVehicleMetadata(
        mcu=fallback.mcu,
        case_id=fallback.case_id,
        ecu_id=fallback.ecu_id,
    )
    return None if neutral.is_empty else neutral


@dataclass(frozen=True)
class RomVehicleMetadata:
    """Structured vehicle, base-family, powertrain, market, and MCU metadata for a ROM image."""

    make: str = ""
    model: str = ""
    submodel: str = ""
    trim: str = ""
    year: str = ""
    market: str = ""
    family: str = ""
    engine: str = ""
    transmission: str = ""
    drivetrain: str = ""
    mcu: str = ""
    case_id: str = ""
    ecu_id: str = ""
    details: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_MAPPING)

    def __post_init__(self) -> None:
        for attr in _VEHICLE_STR_FIELDS:
            object.__setattr__(
                self, attr, _validate_str(getattr(self, attr), f"RomVehicleMetadata.{attr}")
            )
        object.__setattr__(
            self, "details", _freeze_mapping(self.details, "RomVehicleMetadata.details")
        )

    @property
    def is_empty(self) -> bool:
        return not any(getattr(self, attr) for attr in _VEHICLE_STR_FIELDS) and not self.details

    @classmethod
    def from_rom_id(
        cls,
        rom_id: Any,  # noqa: ANN401
        *,
        family_only: bool = False,
    ) -> RomVehicleMetadata | None:
        """Build metadata from a ``RomIdDef`` / duck-typed ``rom_id`` object, or return ``None``."""
        if rom_id is None:
            return None
        mcu = _extract_str_attr(rom_id, "memmodel", "mcu")
        family = _extract_str_attr(rom_id, "family")
        if family_only:
            # Never synthesize donor make/model/submodel/engine onto an unknown variant.
            meta = cls(family=family, mcu=mcu)
            return None if meta.is_empty else meta
        meta = cls(
            make=_extract_str_attr(rom_id, "make"),
            model=_extract_str_attr(rom_id, "model"),
            submodel=_extract_str_attr(rom_id, "submodel"),
            trim=_extract_str_attr(rom_id, "trim"),
            year=_extract_str_attr(rom_id, "year", "years"),
            market=_extract_str_attr(rom_id, "market"),
            family=family,
            engine=_extract_str_attr(rom_id, "engine"),
            transmission=_extract_str_attr(rom_id, "transmission_gears", "transmission"),
            drivetrain=_extract_str_attr(rom_id, "drivetrain"),
            mcu=mcu,
            case_id=_extract_str_attr(rom_id, "case_id"),
            ecu_id=_extract_str_attr(rom_id, "ecu_id"),
        )
        return None if meta.is_empty else meta

    def with_fallback(self, fallback: RomVehicleMetadata | None) -> RomVehicleMetadata:
        """Return metadata filling only empty fields from ``fallback``."""
        if fallback is None or fallback.is_empty:
            return self
        merged_fields: dict[str, Any] = {
            attr: getattr(self, attr) or getattr(fallback, attr) for attr in _VEHICLE_STR_FIELDS
        }
        if self.details or fallback.details:
            merged_details = dict(fallback.details)
            merged_details.update(self.details)
            merged_fields["details"] = merged_details
        return RomVehicleMetadata(**merged_fields)


@dataclass(frozen=True)
class RomFactoryConfigFlag:
    """One factory configuration flag decoded directly from ROM bytes or definition metadata."""

    key: str
    label: str
    value: str
    enabled: bool | None = None
    summary: str = ""
    address: int | None = None
    raw_value: int | None = None
    source: str = "image_bytes"
    details: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_MAPPING)

    def __post_init__(self) -> None:
        key = _require_non_empty_str(self.key, "RomFactoryConfigFlag.key")
        label = _require_non_empty_str(self.label, "RomFactoryConfigFlag.label")
        value = _require_non_empty_str(self.value, "RomFactoryConfigFlag.value")
        if self.enabled is not None:
            _validate_bool(self.enabled, "RomFactoryConfigFlag.enabled")
        summary = _validate_str(self.summary, "RomFactoryConfigFlag.summary")
        if self.address is not None:
            _validate_non_negative_int(self.address, "RomFactoryConfigFlag.address")
        if self.raw_value is not None:
            _validate_non_negative_int(self.raw_value, "RomFactoryConfigFlag.raw_value")
        source = _validate_str(self.source, "RomFactoryConfigFlag.source")
        object.__setattr__(self, "key", key)
        object.__setattr__(self, "label", label)
        object.__setattr__(self, "value", value)
        object.__setattr__(self, "summary", summary)
        object.__setattr__(self, "source", source)
        object.__setattr__(
            self, "details", _freeze_mapping(self.details, "RomFactoryConfigFlag.details")
        )

    @property
    def display_text(self) -> str:
        """Return concise human-readable token for UI summaries."""
        if self.summary:
            return self.summary
        if self.value.lower() == self.label.lower():
            return self.value
        if self.enabled is True and self.value.lower() in _AFFIRMATIVE_FLAG_VALUES:
            return self.label
        return f"{self.label}: {self.value}"


def _validate_vehicle_optional(raw: object, field_name: str) -> RomVehicleMetadata | None:
    if raw is None:
        return None
    if not isinstance(raw, RomVehicleMetadata):
        raise TypeError(
            f"{field_name} must be RomVehicleMetadata or None, got {type(raw).__name__}"
        )
    return raw


def _validate_factory_config(raw: object, field_name: str) -> tuple[RomFactoryConfigFlag, ...]:
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        raise TypeError(
            f"{field_name} must be a sequence of RomFactoryConfigFlag, got {type(raw).__name__}"
        )
    out: list[RomFactoryConfigFlag] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw):
        if not isinstance(item, RomFactoryConfigFlag):
            raise TypeError(
                f"{field_name}[{idx}] must be RomFactoryConfigFlag, got {type(item).__name__}"
            )
        norm_key = item.key.lower()
        if norm_key in seen:
            raise ValueError(f"{field_name}: duplicate key {item.key!r}")
        seen.add(norm_key)
        out.append(item)
    return tuple(out)


def _base_definition_rom_id(insp: RomBuilderInspection) -> Any:  # noqa: ANN401
    res = insp.resolution
    if res is None or res.base_definition is None:
        return None
    return getattr(res.base_definition, "rom_id", None)


def _merge_authoritative_with_fallback(
    primary: RomVehicleMetadata | None,
    fallback: RomVehicleMetadata | None,
) -> RomVehicleMetadata | None:
    if primary is None:
        return fallback
    has_identity = bool(primary.make or primary.model or primary.family)
    scoped_fallback = _neutral_hardware_fallback(fallback) if has_identity else fallback
    return primary.with_fallback(scoped_fallback)


def _source_fallback_rom_id(insp: RomBuilderInspection) -> Any:  # noqa: ANN401
    base_rid = _base_definition_rom_id(insp)
    if base_rid is None:
        return None
    if insp.match_kind == "calibration_variant":
        return base_rid
    if insp.supersession is not None:
        return base_rid if _rom_id_matches(base_rid, insp.supersession.source) else None
    if insp.match_kind == "superseded":
        return base_rid if _rom_id_matches(base_rid, insp.rom_id) else None
    if insp.rom_id:
        return base_rid if _rom_id_matches(base_rid, insp.rom_id) else None
    return base_rid


def _resolve_inspection_vehicle(insp: RomBuilderInspection) -> RomVehicleMetadata | None:
    base_rid = _source_fallback_rom_id(insp)
    if insp.match_kind == "calibration_variant":
        fallback = (
            RomVehicleMetadata.from_rom_id(base_rid, family_only=True)
            if base_rid is not None
            else None
        )
        if insp.vehicle is not None:
            needs_family = (
                not insp.vehicle.family and not insp.vehicle.make and not insp.vehicle.model
            )
            safe_fallback = (
                RomVehicleMetadata(
                    family=fallback.family if needs_family else "",
                    mcu=fallback.mcu,
                )
                if fallback is not None
                else None
            )
            resolved: RomVehicleMetadata | None = insp.vehicle.with_fallback(safe_fallback)
        else:
            resolved = fallback
    else:
        fallback = (
            RomVehicleMetadata.from_rom_id(base_rid, family_only=False)
            if base_rid is not None
            else None
        )
        resolved = _merge_authoritative_with_fallback(insp.vehicle, fallback)

    if insp.supersession is not None and insp.supersession.mcu:
        mcu_fallback = RomVehicleMetadata(mcu=insp.supersession.mcu)
        resolved = mcu_fallback if resolved is None else resolved.with_fallback(mcu_fallback)

    return None if resolved is None or resolved.is_empty else resolved


def _resolve_inspection_target_vehicle(insp: RomBuilderInspection) -> RomVehicleMetadata | None:
    base_rid = _base_definition_rom_id(insp)
    fallback: RomVehicleMetadata | None = None
    if (
        base_rid is not None
        and insp.supersession is not None
        and _rom_id_matches(base_rid, insp.supersession.target)
    ):
        fallback = RomVehicleMetadata.from_rom_id(base_rid, family_only=False)

    resolved = _merge_authoritative_with_fallback(insp.target_vehicle, fallback)
    if (
        resolved is not None
        and not resolved.mcu
        and insp.supersession is not None
        and insp.supersession.mcu
    ):
        resolved = resolved.with_fallback(RomVehicleMetadata(mcu=insp.supersession.mcu))

    return None if resolved is None or resolved.is_empty else resolved


__all__ = [
    "RomFactoryConfigFlag",
    "RomVehicleMetadata",
]
