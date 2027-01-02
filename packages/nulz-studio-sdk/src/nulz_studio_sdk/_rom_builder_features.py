"""Internal capability, feature-spec, diagnostic, and fit-hint models for ``rom_builder``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from nulz_studio_sdk._rom_builder_errors import (
    _EMPTY_MAPPING,
    VALID_ROM_BUILDER_DIAGNOSTIC_SEVERITIES,
    VALID_ROM_BUILDER_FEATURE_OPTION_KINDS,
    VALID_ROM_BUILDER_INT_DISPLAY_FORMATS,
    RomBuilderDiagnosticSeverity,
    RomBuilderFeatureOptionKind,
    RomBuilderIntDisplayFormat,
    _freeze_mapping,
    _require_non_empty_str,
    _validate_bool,
    _validate_finite_number,
    _validate_non_negative_int,
    _validate_optional_str,
    _validate_str,
    _validate_unique_str_tuple,
)
from nulz_studio_sdk.rom_overlays import VALID_ROM_MATCH_KINDS, RomMatchKind


def _choice_identity_key(value: object) -> tuple[bool, object]:
    return (isinstance(value, bool), value)


@dataclass(frozen=True)
class RomBuilderCapabilities:
    """Declared builder capabilities for a ``RomBuilderProvider``."""

    supports_plan: bool = True
    supports_build: bool = True
    supports_rebuild: bool = False
    supports_rollback_to_stock: bool = False
    supports_superseded_upgrade: bool = False
    supports_feature_options: bool = False
    supports_patch_settings_transfer: bool = False
    supported_match_kinds: tuple[RomMatchKind, ...] = ("known_stock",)
    notes: str = ""

    def __post_init__(self) -> None:
        for attr in (
            "supports_plan",
            "supports_build",
            "supports_rebuild",
            "supports_rollback_to_stock",
            "supports_superseded_upgrade",
            "supports_feature_options",
            "supports_patch_settings_transfer",
        ):
            _validate_bool(getattr(self, attr), f"RomBuilderCapabilities.{attr}")
        raw_kinds: object = self.supported_match_kinds
        if isinstance(raw_kinds, (str, bytes)) or not isinstance(raw_kinds, Sequence):
            raise TypeError(
                "RomBuilderCapabilities.supported_match_kinds must be a sequence of RomMatchKind, "
                f"got {type(raw_kinds).__name__}"
            )
        norm_kinds: list[RomMatchKind] = []
        seen: set[str] = set()
        for idx, item in enumerate(raw_kinds):
            if not isinstance(item, str) or item not in VALID_ROM_MATCH_KINDS:
                raise ValueError(
                    f"RomBuilderCapabilities.supported_match_kinds[{idx}]={item!r} is invalid; "
                    f"expected one of {sorted(VALID_ROM_MATCH_KINDS)}"
                )
            if item not in seen:
                seen.add(item)
                norm_kinds.append(item)
        object.__setattr__(self, "supported_match_kinds", tuple(norm_kinds))
        object.__setattr__(self, "notes", _validate_str(self.notes, "RomBuilderCapabilities.notes"))


@dataclass(frozen=True)
class RomBuilderFeatureOptionChoice:
    """One selectable option value for a ``choice`` feature option."""

    value: str | int | float | bool
    label: str
    description: str = ""

    def __post_init__(self) -> None:
        val: object = self.value
        if isinstance(val, bool):
            pass
        elif isinstance(val, (int, float)):
            _validate_finite_number(val, "RomBuilderFeatureOptionChoice.value")
        elif isinstance(val, str):
            pass
        else:
            raise TypeError(
                "RomBuilderFeatureOptionChoice.value must be bool, int, float, or str, "
                f"got {type(val).__name__}"
            )
        object.__setattr__(
            self,
            "label",
            _require_non_empty_str(self.label, "RomBuilderFeatureOptionChoice.label"),
        )
        object.__setattr__(
            self,
            "description",
            _validate_str(self.description, "RomBuilderFeatureOptionChoice.description"),
        )


def _validate_bound_value(
    value: float,
    *,
    kind: RomBuilderFeatureOptionKind,
    field_name: str,
) -> float:
    if kind == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{field_name} must be an int for kind='int', got {value!r}")
        return value
    return _validate_finite_number(value, field_name)


def _validate_option_bounds(
    min_value: float | None,
    max_value: float | None,
    step: float | None,
    *,
    kind: RomBuilderFeatureOptionKind,
    option_id: str,
) -> None:
    if min_value is not None:
        _validate_bound_value(min_value, kind=kind, field_name=f"option {option_id!r}.min_value")
    if max_value is not None:
        _validate_bound_value(max_value, kind=kind, field_name=f"option {option_id!r}.max_value")
    if step is not None:
        num_step = _validate_bound_value(step, kind=kind, field_name=f"option {option_id!r}.step")
        if float(num_step) <= 0.0:
            raise ValueError(f"option {option_id!r}.step must be > 0, got {step!r}")
    if min_value is not None and max_value is not None and float(min_value) > float(max_value):
        raise ValueError(
            f"option {option_id!r}: min_value ({min_value!r}) exceeds max_value ({max_value!r})"
        )


def _validate_numeric_option_default(
    spec: RomBuilderFeatureOptionSpec,
    option_id: str,
    default: object,
) -> None:
    if spec.kind == "int":
        if isinstance(default, bool) or not isinstance(default, int):
            raise ValueError(f"option {option_id!r}.default must be an int, got {default!r}")
        num_default = float(default)
    else:
        num_default = float(_validate_finite_number(default, f"option {option_id!r}.default"))
    if spec.min_value is not None and num_default < float(spec.min_value):
        raise ValueError(
            f"option {option_id!r}.default ({default!r}) is below min_value ({spec.min_value!r})"
        )
    if spec.max_value is not None and num_default > float(spec.max_value):
        raise ValueError(
            f"option {option_id!r}.default ({default!r}) exceeds max_value ({spec.max_value!r})"
        )


def _validate_option_default(
    spec: RomBuilderFeatureOptionSpec,
    option_id: str,
    choices: tuple[RomBuilderFeatureOptionChoice, ...],
) -> None:
    default = spec.default
    if default is None:
        return
    if spec.kind == "bool":
        _validate_bool(default, f"option {option_id!r}.default")
        return
    if spec.kind == "string":
        if not isinstance(default, str):
            raise ValueError(f"option {option_id!r}.default must be a str, got {default!r}")
        return
    if spec.kind == "choice":
        allowed = {_choice_identity_key(c.value) for c in choices}
        if not isinstance(default, (bool, int, float, str)) or (
            _choice_identity_key(default) not in allowed
        ):
            raise ValueError(
                f"option {option_id!r}.default {default!r} is not among declared choices"
            )
        return
    _validate_numeric_option_default(spec, option_id, default)


def _validate_option_choices(
    raw_choices: object,
    *,
    kind: RomBuilderFeatureOptionKind,
    option_id: str,
) -> tuple[RomBuilderFeatureOptionChoice, ...]:
    if isinstance(raw_choices, (str, bytes)) or not isinstance(raw_choices, Sequence):
        raise TypeError(
            f"option {option_id!r}.choices must be a sequence of RomBuilderFeatureOptionChoice, "
            f"got {type(raw_choices).__name__}"
        )
    norm_choices: list[RomBuilderFeatureOptionChoice] = []
    seen_vals: set[tuple[bool, object]] = set()
    for idx, item in enumerate(raw_choices):
        if not isinstance(item, RomBuilderFeatureOptionChoice):
            raise TypeError(
                f"option {option_id!r}.choices[{idx}] must be RomBuilderFeatureOptionChoice, "
                f"got {type(item).__name__}"
            )
        key = _choice_identity_key(item.value)
        if key in seen_vals:
            raise ValueError(f"option {option_id!r}: duplicate choice value {item.value!r}")
        seen_vals.add(key)
        norm_choices.append(item)
    choices_tuple = tuple(norm_choices)
    if kind == "choice" and not choices_tuple:
        raise ValueError(
            f"option {option_id!r} with kind='choice' must declare at least one choice"
        )
    return choices_tuple


def _validate_hex_non_negative(spec: RomBuilderFeatureOptionSpec, option_id: str) -> None:
    if spec.display_format != "hex":
        return
    for bound_name, bound_val in (
        ("min_value", spec.min_value),
        ("max_value", spec.max_value),
        ("default", spec.default),
    ):
        if isinstance(bound_val, int) and not isinstance(bound_val, bool) and bound_val < 0:
            raise ValueError(
                f"option {option_id!r}.{bound_name} must be >= 0 for display_format='hex', "
                f"got {bound_val!r}"
            )


@dataclass(frozen=True)
class RomBuilderFeatureOptionSpec:
    """Declarative per-feature option descriptor for ``RomBuilderFeatureSpec``."""

    option_id: str
    label: str
    kind: RomBuilderFeatureOptionKind = "bool"
    default: bool | int | float | str | None = None
    description: str = ""
    unit: str = ""
    min_value: int | float | None = None
    max_value: int | float | None = None
    step: int | float | None = None
    choices: tuple[RomBuilderFeatureOptionChoice, ...] = ()
    auto_label: str = ""
    display_format: RomBuilderIntDisplayFormat = "decimal"
    advanced: bool = False

    def __post_init__(self) -> None:
        oid = _require_non_empty_str(self.option_id, "RomBuilderFeatureOptionSpec.option_id")
        label = _require_non_empty_str(self.label, f"option {oid!r}.label")
        if (
            not isinstance(self.kind, str)
            or self.kind not in VALID_ROM_BUILDER_FEATURE_OPTION_KINDS
        ):
            raise ValueError(
                f"option {oid!r}: unsupported kind {self.kind!r}; "
                f"expected one of {sorted(VALID_ROM_BUILDER_FEATURE_OPTION_KINDS)}"
            )
        if (
            not isinstance(self.display_format, str)
            or self.display_format not in VALID_ROM_BUILDER_INT_DISPLAY_FORMATS
        ):
            raise ValueError(
                f"option {oid!r}: unsupported display_format {self.display_format!r}; "
                f"expected one of {sorted(VALID_ROM_BUILDER_INT_DISPLAY_FORMATS)}"
            )
        if self.display_format != "decimal" and self.kind != "int":
            raise ValueError(
                f"option {oid!r}.display_format={self.display_format!r} is only supported "
                "for kind='int'"
            )
        _validate_bool(self.advanced, f"option {oid!r}.advanced")
        auto_label = _validate_str(self.auto_label, f"option {oid!r}.auto_label")
        if auto_label:
            if self.kind != "int":
                raise ValueError(f"option {oid!r}.auto_label is only supported for kind='int'")
            if self.default is not None:
                raise ValueError(
                    f"option {oid!r}.auto_label requires default=None so omitted option keys "
                    "unambiguously represent Auto mode"
                )
        _validate_option_bounds(
            self.min_value,
            self.max_value,
            self.step,
            kind=self.kind,
            option_id=oid,
        )
        choices_tuple = _validate_option_choices(self.choices, kind=self.kind, option_id=oid)
        _validate_option_default(self, oid, choices_tuple)
        _validate_hex_non_negative(self, oid)
        object.__setattr__(self, "option_id", oid)
        object.__setattr__(self, "label", label)
        object.__setattr__(
            self, "description", _validate_str(self.description, f"option {oid!r}.description")
        )
        object.__setattr__(self, "unit", _validate_str(self.unit, f"option {oid!r}.unit"))
        object.__setattr__(self, "choices", choices_tuple)
        object.__setattr__(self, "auto_label", auto_label)

    @property
    def supports_auto(self) -> bool:
        """Return True when this option declares an Auto mode via ``auto_label``."""
        return bool(self.auto_label)


@dataclass(frozen=True)
class RomBuilderFeatureSpec:
    """Layout-aware feature descriptor returned by ``RomBuilderProvider.inspect()``."""

    feature_id: str
    label: str
    category: str = ""
    description: str = ""
    requires: tuple[str, ...] = ()
    conflicts_with: tuple[str, ...] = ()
    enhances: tuple[str, ...] = ()
    available: bool = True
    unavailable_reason: str = ""
    installed: bool = False
    default_selected: bool = False
    estimated_flash_bytes: int = 0
    estimated_ram_bytes: int = 0
    hardware_verified: bool = True
    options: tuple[RomBuilderFeatureOptionSpec, ...] = ()
    details: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_MAPPING)

    def __post_init__(self) -> None:
        fid = _require_non_empty_str(self.feature_id, "RomBuilderFeatureSpec.feature_id")
        label = _require_non_empty_str(self.label, f"feature {fid!r}.label")
        requires = _validate_unique_str_tuple(self.requires, f"feature {fid!r}.requires")
        conflicts = _validate_unique_str_tuple(
            self.conflicts_with, f"feature {fid!r}.conflicts_with"
        )
        enhances = _validate_unique_str_tuple(self.enhances, f"feature {fid!r}.enhances")
        self._validate_relations(fid, requires, conflicts, enhances)
        for attr in ("available", "installed", "default_selected", "hardware_verified"):
            _validate_bool(getattr(self, attr), f"feature {fid!r}.{attr}")
        if not self.available and self.default_selected:
            raise ValueError(
                f"feature {fid!r}: default_selected cannot be True when available=False"
            )
        _validate_non_negative_int(
            self.estimated_flash_bytes, f"feature {fid!r}.estimated_flash_bytes"
        )
        _validate_non_negative_int(self.estimated_ram_bytes, f"feature {fid!r}.estimated_ram_bytes")
        options_tuple = self._validate_options(fid, self.options)
        object.__setattr__(self, "feature_id", fid)
        object.__setattr__(self, "label", label)
        object.__setattr__(
            self, "category", _validate_str(self.category, f"feature {fid!r}.category")
        )
        object.__setattr__(
            self, "description", _validate_str(self.description, f"feature {fid!r}.description")
        )
        object.__setattr__(self, "requires", requires)
        object.__setattr__(self, "conflicts_with", conflicts)
        object.__setattr__(self, "enhances", enhances)
        object.__setattr__(
            self,
            "unavailable_reason",
            _validate_str(self.unavailable_reason, f"feature {fid!r}.unavailable_reason"),
        )
        object.__setattr__(self, "options", options_tuple)
        object.__setattr__(
            self, "details", _freeze_mapping(self.details, f"feature {fid!r}.details")
        )

    @staticmethod
    def _validate_relations(
        fid: str,
        requires: tuple[str, ...],
        conflicts: tuple[str, ...],
        enhances: tuple[str, ...],
    ) -> None:
        if fid in requires:
            raise ValueError(f"feature {fid!r} cannot require itself")
        if fid in conflicts:
            raise ValueError(f"feature {fid!r} cannot conflict with itself")
        if fid in enhances:
            raise ValueError(f"feature {fid!r} cannot enhance itself")
        overlap = sorted(set(requires) & set(conflicts))
        if overlap:
            raise ValueError(f"feature {fid!r}: requires and conflicts_with overlap on {overlap!r}")

    @staticmethod
    def _validate_options(
        fid: str,
        raw_options: object,
    ) -> tuple[RomBuilderFeatureOptionSpec, ...]:
        if isinstance(raw_options, (str, bytes)) or not isinstance(raw_options, Sequence):
            raise TypeError(
                f"feature {fid!r}.options must be a sequence of RomBuilderFeatureOptionSpec, "
                f"got {type(raw_options).__name__}"
            )
        out: list[RomBuilderFeatureOptionSpec] = []
        seen: set[str] = set()
        for idx, item in enumerate(raw_options):
            if not isinstance(item, RomBuilderFeatureOptionSpec):
                raise TypeError(
                    f"feature {fid!r}.options[{idx}] must be RomBuilderFeatureOptionSpec, "
                    f"got {type(item).__name__}"
                )
            if item.option_id in seen:
                raise ValueError(f"feature {fid!r}: duplicate option_id {item.option_id!r}")
            seen.add(item.option_id)
            out.append(item)
        return tuple(out)


@dataclass(frozen=True)
class RomBuilderDiagnostic:
    """Structured diagnostic message emitted during ROM inspection, planning, or building."""

    code: str
    message: str
    severity: RomBuilderDiagnosticSeverity = "warning"
    feature_id: str | None = None
    details: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_MAPPING)

    def __post_init__(self) -> None:
        code = _require_non_empty_str(self.code, "RomBuilderDiagnostic.code")
        msg = _require_non_empty_str(self.message, "RomBuilderDiagnostic.message")
        if (
            not isinstance(self.severity, str)
            or self.severity not in VALID_ROM_BUILDER_DIAGNOSTIC_SEVERITIES
        ):
            raise ValueError(
                f"RomBuilderDiagnostic.severity={self.severity!r} is invalid; "
                f"expected one of {sorted(VALID_ROM_BUILDER_DIAGNOSTIC_SEVERITIES)}"
            )
        object.__setattr__(self, "code", code)
        object.__setattr__(self, "message", msg)
        object.__setattr__(
            self,
            "feature_id",
            _validate_optional_str(self.feature_id, "RomBuilderDiagnostic.feature_id"),
        )
        object.__setattr__(
            self, "details", _freeze_mapping(self.details, "RomBuilderDiagnostic.details")
        )


@dataclass(frozen=True)
class RomBuilderFeatureFitHint:
    """Incremental fit estimate for toggling an additional feature under the current plan."""

    feature_id: str
    fits: bool
    reason: str = ""
    required_flash_bytes: int = 0
    required_ram_bytes: int = 0
    overflow_flash_bytes: int = 0
    overflow_ram_bytes: int = 0
    fragmentation_blocked: bool = False

    def __post_init__(self) -> None:
        fid = _require_non_empty_str(self.feature_id, "RomBuilderFeatureFitHint.feature_id")
        fits = _validate_bool(self.fits, f"fit_hint {fid!r}.fits")
        _validate_non_negative_int(
            self.required_flash_bytes, f"fit_hint {fid!r}.required_flash_bytes"
        )
        _validate_non_negative_int(self.required_ram_bytes, f"fit_hint {fid!r}.required_ram_bytes")
        overflow_flash = _validate_non_negative_int(
            self.overflow_flash_bytes, f"fit_hint {fid!r}.overflow_flash_bytes"
        )
        overflow_ram = _validate_non_negative_int(
            self.overflow_ram_bytes, f"fit_hint {fid!r}.overflow_ram_bytes"
        )
        frag = _validate_bool(self.fragmentation_blocked, f"fit_hint {fid!r}.fragmentation_blocked")
        if fits and (overflow_flash > 0 or overflow_ram > 0 or frag):
            raise ValueError(
                f"fit_hint {fid!r}: fits=True cannot report overflow or fragmentation_blocked"
            )
        object.__setattr__(self, "feature_id", fid)
        object.__setattr__(self, "reason", _validate_str(self.reason, f"fit_hint {fid!r}.reason"))


__all__ = [
    "RomBuilderCapabilities",
    "RomBuilderDiagnostic",
    "RomBuilderFeatureFitHint",
    "RomBuilderFeatureOptionChoice",
    "RomBuilderFeatureOptionSpec",
    "RomBuilderFeatureSpec",
]
