"""Internal inspection, request, plan, progress, and result models for ``rom_builder``."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from nulz_studio_sdk._rom_builder_budget import (
    MemoryWindowSpec,
    ResourceBudgetSummary,
    _validate_budget_optional,
    _validate_windows_for_space,
)
from nulz_studio_sdk._rom_builder_errors import (
    _EMPTY_MAPPING,
    VALID_ROM_BUILDER_ACTION_KINDS,
    VALID_ROM_BUILDER_CALIBRATION_MODES,
    RomBuilderActionKind,
    RomBuilderCalibrationMode,
    _freeze_mapping,
    _require_non_empty_str,
    _validate_bool,
    _validate_finite_number,
    _validate_non_negative_int,
    _validate_sha256_optional,
    _validate_str,
    _validate_unique_str_tuple,
)
from nulz_studio_sdk._rom_builder_features import (
    RomBuilderDiagnostic,
    RomBuilderFeatureFitHint,
    RomBuilderFeatureSpec,
)
from nulz_studio_sdk._rom_builder_meta import (
    RomFactoryConfigFlag,
    RomVehicleMetadata,
    _resolve_inspection_target_vehicle,
    _resolve_inspection_vehicle,
    _validate_factory_config,
    _validate_vehicle_optional,
)
from nulz_studio_sdk.flashing import FlashWriteConstraints
from nulz_studio_sdk.rom_overlays import RomImageResolution, RomMatchKind
from nulz_studio_sdk.rom_supersession import RomSupersession

if TYPE_CHECKING:
    from nulz_studio_sdk.rom import ChecksumReport

_EMPTY_FIT_HINTS: Mapping[str, RomBuilderFeatureFitHint] = MappingProxyType({})
_EMPTY_OPTION_MAP: Mapping[str, Mapping[str, Any]] = MappingProxyType({})


def _validate_diagnostics(raw: object, field_name: str) -> tuple[RomBuilderDiagnostic, ...]:
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        raise TypeError(
            f"{field_name} must be a sequence of RomBuilderDiagnostic, got {type(raw).__name__}"
        )
    out: list[RomBuilderDiagnostic] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, RomBuilderDiagnostic):
            raise TypeError(
                f"{field_name}[{idx}] must be RomBuilderDiagnostic, got {type(item).__name__}"
            )
        out.append(item)
    return tuple(out)


def _validate_features(raw: object, field_name: str) -> tuple[RomBuilderFeatureSpec, ...]:
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        raise TypeError(
            f"{field_name} must be a sequence of RomBuilderFeatureSpec, got {type(raw).__name__}"
        )
    out: list[RomBuilderFeatureSpec] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw):
        if not isinstance(item, RomBuilderFeatureSpec):
            raise TypeError(
                f"{field_name}[{idx}] must be RomBuilderFeatureSpec, got {type(item).__name__}"
            )
        if item.feature_id in seen:
            raise ValueError(f"{field_name}: duplicate feature_id {item.feature_id!r}")
        seen.add(item.feature_id)
        out.append(item)
    return tuple(out)


def _validate_feature_options_map(
    raw: object,
    field_name: str = "RomBuilderRequest.feature_options",
) -> Mapping[str, Mapping[str, Any]]:
    if raw is None:
        return _EMPTY_OPTION_MAP
    if not isinstance(raw, Mapping):
        raise TypeError(f"{field_name} must be a mapping, got {type(raw).__name__}")
    if not raw:
        return _EMPTY_OPTION_MAP
    out: dict[str, Mapping[str, Any]] = {}
    for feat_key, opt_map in raw.items():
        fid = _require_non_empty_str(feat_key, f"{field_name} feature key")
        out[fid] = _freeze_mapping(opt_map, f"{field_name}[{fid!r}]")
    return MappingProxyType(out)


def _validate_fit_hints_map(raw: object) -> Mapping[str, RomBuilderFeatureFitHint]:
    if raw is None:
        return _EMPTY_FIT_HINTS
    if not isinstance(raw, Mapping):
        raise TypeError(
            f"RomBuilderPlan.feature_fit_hints must be a mapping, got {type(raw).__name__}"
        )
    if not raw:
        return _EMPTY_FIT_HINTS
    out: dict[str, RomBuilderFeatureFitHint] = {}
    for key, hint in raw.items():
        fid = _require_non_empty_str(key, "RomBuilderPlan.feature_fit_hints key")
        if not isinstance(hint, RomBuilderFeatureFitHint):
            raise TypeError(
                f"RomBuilderPlan.feature_fit_hints[{fid!r}] must be RomBuilderFeatureFitHint, "
                f"got {type(hint).__name__}"
            )
        if hint.feature_id != fid:
            raise ValueError(
                f"RomBuilderPlan.feature_fit_hints key {fid!r} does not match "
                f"hint.feature_id {hint.feature_id!r}"
            )
        out[fid] = hint
    return MappingProxyType(out)


def _validate_suggested_filename(raw: object) -> str:
    cleaned = _validate_str(raw, "RomBuilderResult.suggested_filename")
    if not cleaned:
        return ""
    if (
        "\x00" in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or ":" in cleaned
        or cleaned in (".", "..")
    ):
        raise ValueError(
            "RomBuilderResult.suggested_filename must be a bare filename without path "
            f"separators, colons, or traversal segments, got {raw!r}"
        )
    return cleaned


@dataclass(frozen=True)
class RomBuilderInspection:
    """Layout, feature-catalog, and eligibility inspection of an input ROM image."""

    provider_id: str
    supported: bool
    resolution: RomImageResolution | None = None
    source_sha256: str = ""
    image_size: int = 0
    rom_id: str = ""
    code_layout_id: str = ""
    checksum_layout_id: str = ""
    features: tuple[RomBuilderFeatureSpec, ...] = ()
    flash_windows: tuple[MemoryWindowSpec, ...] = ()
    ram_windows: tuple[MemoryWindowSpec, ...] = ()
    supersession: RomSupersession | None = None
    requires_target_base_image: bool = False
    can_rebuild_in_place: bool = False
    patch_format: str = ""
    installed_patch_pack_version: str = ""
    available_patch_pack_version: str = ""
    unsupported_reason: str = ""
    diagnostics: tuple[RomBuilderDiagnostic, ...] = ()
    details: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_MAPPING)
    vehicle: RomVehicleMetadata | None = None
    factory_config: tuple[RomFactoryConfigFlag, ...] = ()
    target_vehicle: RomVehicleMetadata | None = None
    target_factory_config: tuple[RomFactoryConfigFlag, ...] = ()

    def __post_init__(self) -> None:
        pid = _require_non_empty_str(self.provider_id, "RomBuilderInspection.provider_id")
        supported = _validate_bool(self.supported, "RomBuilderInspection.supported")
        if self.resolution is not None and not isinstance(self.resolution, RomImageResolution):
            raise TypeError(
                "RomBuilderInspection.resolution must be RomImageResolution or None, "
                f"got {type(self.resolution).__name__}"
            )
        if self.supersession is not None and not isinstance(self.supersession, RomSupersession):
            raise TypeError(
                "RomBuilderInspection.supersession must be RomSupersession or None, "
                f"got {type(self.supersession).__name__}"
            )
        _validate_bool(
            self.requires_target_base_image, "RomBuilderInspection.requires_target_base_image"
        )
        can_rebuild = _validate_bool(
            self.can_rebuild_in_place, "RomBuilderInspection.can_rebuild_in_place"
        )
        if not supported and can_rebuild:
            raise ValueError(
                "RomBuilderInspection.can_rebuild_in_place cannot be True when supported=False"
            )
        _validate_non_negative_int(self.image_size, "RomBuilderInspection.image_size")
        object.__setattr__(self, "provider_id", pid)
        object.__setattr__(
            self,
            "source_sha256",
            _validate_sha256_optional(self.source_sha256, "RomBuilderInspection.source_sha256"),
        )
        for attr in (
            "rom_id",
            "code_layout_id",
            "checksum_layout_id",
            "patch_format",
            "installed_patch_pack_version",
            "available_patch_pack_version",
            "unsupported_reason",
        ):
            object.__setattr__(
                self, attr, _validate_str(getattr(self, attr), f"RomBuilderInspection.{attr}")
            )
        object.__setattr__(
            self, "features", _validate_features(self.features, "RomBuilderInspection.features")
        )
        object.__setattr__(
            self,
            "flash_windows",
            _validate_windows_for_space(
                self.flash_windows, "flash", "RomBuilderInspection.flash_windows"
            ),
        )
        object.__setattr__(
            self,
            "ram_windows",
            _validate_windows_for_space(
                self.ram_windows, "ram", "RomBuilderInspection.ram_windows"
            ),
        )
        object.__setattr__(
            self,
            "diagnostics",
            _validate_diagnostics(self.diagnostics, "RomBuilderInspection.diagnostics"),
        )
        object.__setattr__(
            self, "details", _freeze_mapping(self.details, "RomBuilderInspection.details")
        )
        object.__setattr__(
            self,
            "vehicle",
            _validate_vehicle_optional(self.vehicle, "RomBuilderInspection.vehicle"),
        )
        object.__setattr__(
            self,
            "factory_config",
            _validate_factory_config(self.factory_config, "RomBuilderInspection.factory_config"),
        )
        object.__setattr__(
            self,
            "target_vehicle",
            _validate_vehicle_optional(self.target_vehicle, "RomBuilderInspection.target_vehicle"),
        )
        object.__setattr__(
            self,
            "target_factory_config",
            _validate_factory_config(
                self.target_factory_config, "RomBuilderInspection.target_factory_config"
            ),
        )

    @property
    def match_kind(self) -> RomMatchKind | None:
        return self.resolution.match_kind if self.resolution is not None else None

    @property
    def installed_features(self) -> tuple[str, ...]:
        return tuple(feat.feature_id for feat in self.features if feat.installed)

    @property
    def errors(self) -> tuple[RomBuilderDiagnostic, ...]:
        return tuple(diag for diag in self.diagnostics if diag.severity == "error")

    def feature_by_id(self, feature_id: str) -> RomBuilderFeatureSpec | None:
        key = feature_id.strip()
        for feat in self.features:
            if feat.feature_id == key:
                return feat
        return None

    def factory_config_by_key(self, key: str) -> RomFactoryConfigFlag | None:
        target = key.strip().lower()
        for flag in self.factory_config:
            if flag.key.lower() == target:
                return flag
        return None

    def target_factory_config_by_key(self, key: str) -> RomFactoryConfigFlag | None:
        target = key.strip().lower()
        for flag in self.target_factory_config:
            if flag.key.lower() == target:
                return flag
        return None

    def resolved_vehicle(self) -> RomVehicleMetadata | None:
        """Return effective source vehicle metadata with ``base_definition.rom_id`` fallback."""
        return _resolve_inspection_vehicle(self)

    def resolved_target_vehicle(self) -> RomVehicleMetadata | None:
        """Return effective superseded target vehicle metadata with safe fallback."""
        return _resolve_inspection_target_vehicle(self)


@dataclass(frozen=True)
class RomBuilderRequest:
    """Immutable build/plan request passed to ``RomBuilderProvider.plan()`` and ``build()``."""

    selected_features: tuple[str, ...] = ()
    feature_options: Mapping[str, Mapping[str, Any]] = field(
        default_factory=lambda: _EMPTY_OPTION_MAP
    )
    calibration_mode: RomBuilderCalibrationMode = "clean_defaults"
    confirm_superseded: bool = False
    expected_source_sha256: str = ""
    target_base_image: bytes | None = None

    def __post_init__(self) -> None:
        selected = _validate_unique_str_tuple(
            self.selected_features, "RomBuilderRequest.selected_features"
        )
        options = _validate_feature_options_map(self.feature_options)
        if (
            not isinstance(self.calibration_mode, str)
            or self.calibration_mode not in VALID_ROM_BUILDER_CALIBRATION_MODES
        ):
            raise ValueError(
                f"RomBuilderRequest.calibration_mode={self.calibration_mode!r} is invalid; "
                f"expected one of {sorted(VALID_ROM_BUILDER_CALIBRATION_MODES)}"
            )
        _validate_bool(self.confirm_superseded, "RomBuilderRequest.confirm_superseded")
        expected_sha = _validate_sha256_optional(
            self.expected_source_sha256, "RomBuilderRequest.expected_source_sha256"
        )
        raw_target: object = self.target_base_image
        norm_target: bytes | None
        if raw_target is None:
            norm_target = None
        elif isinstance(raw_target, (bytes, bytearray)):
            norm_target = bytes(raw_target)
            if not norm_target:
                raise ValueError("RomBuilderRequest.target_base_image cannot be empty")
        else:
            raise TypeError(
                "RomBuilderRequest.target_base_image must be bytes, bytearray, or None, "
                f"got {type(raw_target).__name__}"
            )
        object.__setattr__(self, "selected_features", selected)
        object.__setattr__(self, "feature_options", options)
        object.__setattr__(self, "expected_source_sha256", expected_sha)
        object.__setattr__(self, "target_base_image", norm_target)


def _validate_plan_feature_sets(
    *,
    effective: tuple[str, ...],
    added: tuple[str, ...],
    removed: tuple[str, ...],
    kept: tuple[str, ...],
    auto_enabled: tuple[str, ...],
) -> None:
    added_set = set(added)
    removed_set = set(removed)
    kept_set = set(kept)
    effective_set = set(effective)
    if added_set & removed_set:
        raise ValueError(
            "RomBuilderPlan added_features and removed_features overlap: "
            f"{sorted(added_set & removed_set)!r}"
        )
    if added_set & kept_set:
        raise ValueError(
            "RomBuilderPlan added_features and kept_features overlap: "
            f"{sorted(added_set & kept_set)!r}"
        )
    if kept_set & removed_set:
        raise ValueError(
            "RomBuilderPlan kept_features and removed_features overlap: "
            f"{sorted(kept_set & removed_set)!r}"
        )
    if removed_set & effective_set:
        raise ValueError(
            "RomBuilderPlan removed_features and effective_features overlap: "
            f"{sorted(removed_set & effective_set)!r}"
        )
    not_effective_auto = sorted(set(auto_enabled) - effective_set)
    if not_effective_auto:
        raise ValueError(
            "RomBuilderPlan auto_enabled_dependencies must be a subset of effective_features: "
            f"{not_effective_auto!r}"
        )
    not_effective_active = sorted((added_set | kept_set) - effective_set)
    if not_effective_active:
        raise ValueError(
            "RomBuilderPlan added_features and kept_features must be subsets of "
            f"effective_features: {not_effective_active!r}"
        )


@dataclass(frozen=True)
class RomBuilderPlan:
    """Side-effect-free resource budget, diff, and constraint plan for a ``RomBuilderRequest``.

    ``requires_superseded_confirmation`` and ``requires_target_base_image`` indicate
    unsatisfied preconditions of the current ``RomBuilderRequest``; when either is True,
    ``valid`` must be False (budgets and write constraints remain populated for UI preview).
    """

    provider_id: str
    valid: bool
    action_kind: RomBuilderActionKind = "build"
    effective_features: tuple[str, ...] = ()
    added_features: tuple[str, ...] = ()
    removed_features: tuple[str, ...] = ()
    kept_features: tuple[str, ...] = ()
    auto_enabled_dependencies: tuple[str, ...] = ()
    flash_budget: ResourceBudgetSummary | None = None
    ram_budget: ResourceBudgetSummary | None = None
    write_constraints: FlashWriteConstraints = field(default_factory=FlashWriteConstraints)
    feature_fit_hints: Mapping[str, RomBuilderFeatureFitHint] = field(
        default_factory=lambda: _EMPTY_FIT_HINTS
    )
    diagnostics: tuple[RomBuilderDiagnostic, ...] = ()
    calibration_mode: RomBuilderCalibrationMode = "clean_defaults"
    requires_superseded_confirmation: bool = False
    requires_target_base_image: bool = False
    details: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_MAPPING)
    effective_feature_options: Mapping[str, Mapping[str, Any]] = field(
        default_factory=lambda: _EMPTY_OPTION_MAP
    )

    def __post_init__(self) -> None:
        pid = _require_non_empty_str(self.provider_id, "RomBuilderPlan.provider_id")
        valid = _validate_bool(self.valid, "RomBuilderPlan.valid")
        if (
            not isinstance(self.action_kind, str)
            or self.action_kind not in VALID_ROM_BUILDER_ACTION_KINDS
        ):
            raise ValueError(
                f"RomBuilderPlan.action_kind={self.action_kind!r} is invalid; "
                f"expected one of {sorted(VALID_ROM_BUILDER_ACTION_KINDS)}"
            )
        if (
            not isinstance(self.calibration_mode, str)
            or self.calibration_mode not in VALID_ROM_BUILDER_CALIBRATION_MODES
        ):
            raise ValueError(
                f"RomBuilderPlan.calibration_mode={self.calibration_mode!r} is invalid; "
                f"expected one of {sorted(VALID_ROM_BUILDER_CALIBRATION_MODES)}"
            )
        _validate_bool(
            self.requires_superseded_confirmation,
            "RomBuilderPlan.requires_superseded_confirmation",
        )
        _validate_bool(
            self.requires_target_base_image,
            "RomBuilderPlan.requires_target_base_image",
        )
        effective = _validate_unique_str_tuple(
            self.effective_features, "RomBuilderPlan.effective_features"
        )
        added = _validate_unique_str_tuple(self.added_features, "RomBuilderPlan.added_features")
        removed = _validate_unique_str_tuple(
            self.removed_features, "RomBuilderPlan.removed_features"
        )
        kept = _validate_unique_str_tuple(self.kept_features, "RomBuilderPlan.kept_features")
        auto_enabled = _validate_unique_str_tuple(
            self.auto_enabled_dependencies, "RomBuilderPlan.auto_enabled_dependencies"
        )
        _validate_plan_feature_sets(
            effective=effective,
            added=added,
            removed=removed,
            kept=kept,
            auto_enabled=auto_enabled,
        )
        flash_budget = _validate_budget_optional(
            self.flash_budget, expected_space="flash", field_name="RomBuilderPlan.flash_budget"
        )
        ram_budget = _validate_budget_optional(
            self.ram_budget, expected_space="ram", field_name="RomBuilderPlan.ram_budget"
        )
        if not isinstance(self.write_constraints, FlashWriteConstraints):
            raise TypeError(
                "RomBuilderPlan.write_constraints must be FlashWriteConstraints, "
                f"got {type(self.write_constraints).__name__}"
            )
        fit_hints = _validate_fit_hints_map(self.feature_fit_hints)
        diagnostics = _validate_diagnostics(self.diagnostics, "RomBuilderPlan.diagnostics")
        effective_options = _validate_feature_options_map(
            self.effective_feature_options, "RomBuilderPlan.effective_feature_options"
        )
        if valid:
            if self.requires_superseded_confirmation or self.requires_target_base_image:
                raise ValueError(
                    "RomBuilderPlan.valid cannot be True while requires_superseded_confirmation "
                    "or requires_target_base_image is unsatisfied"
                )
            if flash_budget is not None and not flash_budget.fits:
                raise ValueError("RomBuilderPlan.valid cannot be True when flash_budget.fits=False")
            if ram_budget is not None and not ram_budget.fits:
                raise ValueError("RomBuilderPlan.valid cannot be True when ram_budget.fits=False")
            if any(diag.severity == "error" for diag in diagnostics):
                raise ValueError(
                    "RomBuilderPlan.valid cannot be True when error diagnostics are present"
                )
        object.__setattr__(self, "provider_id", pid)
        object.__setattr__(self, "effective_features", effective)
        object.__setattr__(self, "added_features", added)
        object.__setattr__(self, "removed_features", removed)
        object.__setattr__(self, "kept_features", kept)
        object.__setattr__(self, "auto_enabled_dependencies", auto_enabled)
        object.__setattr__(self, "feature_fit_hints", fit_hints)
        object.__setattr__(self, "diagnostics", diagnostics)
        object.__setattr__(self, "details", _freeze_mapping(self.details, "RomBuilderPlan.details"))
        object.__setattr__(self, "effective_feature_options", effective_options)

    @property
    def errors(self) -> tuple[RomBuilderDiagnostic, ...]:
        return tuple(diag for diag in self.diagnostics if diag.severity == "error")

    @property
    def warnings(self) -> tuple[RomBuilderDiagnostic, ...]:
        return tuple(diag for diag in self.diagnostics if diag.severity == "warning")

    def effective_option_value(
        self,
        feature_id: str,
        option_id: str,
        default: Any = None,  # noqa: ANN401
    ) -> Any:  # noqa: ANN401
        """Return the resolved effective value for ``(feature_id, option_id)``, or ``default``."""
        fid = feature_id.strip()
        oid = option_id.strip()
        feat_opts = self.effective_feature_options.get(fid)
        if feat_opts is not None and oid in feat_opts:
            val = feat_opts[oid]
            if val is not None:
                return val
        return default


@dataclass(frozen=True)
class RomBuilderProgress:
    """Progress snapshot reported by ``RomBuilderProvider.build(..., on_progress=...)``."""

    stage: str
    fraction: float = 0.0
    message: str = ""
    step_index: int | None = None
    step_total: int | None = None

    def __post_init__(self) -> None:
        stage = _require_non_empty_str(self.stage, "RomBuilderProgress.stage")
        frac = float(_validate_finite_number(self.fraction, "RomBuilderProgress.fraction"))
        if not (0.0 <= frac <= 1.0):
            raise ValueError(f"RomBuilderProgress.fraction must be in [0.0, 1.0], got {frac!r}")
        step_idx = (
            None
            if self.step_index is None
            else _validate_non_negative_int(self.step_index, "RomBuilderProgress.step_index")
        )
        step_tot = (
            None
            if self.step_total is None
            else _validate_non_negative_int(self.step_total, "RomBuilderProgress.step_total")
        )
        if step_tot is not None and step_tot < 1:
            raise ValueError(f"RomBuilderProgress.step_total must be >= 1, got {step_tot!r}")
        if step_idx is not None and step_tot is not None and step_idx > step_tot:
            raise ValueError(
                f"RomBuilderProgress.step_index ({step_idx}) exceeds step_total ({step_tot})"
            )
        object.__setattr__(self, "stage", stage)
        object.__setattr__(self, "fraction", frac)
        object.__setattr__(
            self, "message", _validate_str(self.message, "RomBuilderProgress.message")
        )


def _validate_result_bytes_and_sha256(raw_bytes: object, raw_sha: object) -> tuple[bytes, str]:
    if not isinstance(raw_bytes, (bytes, bytearray)):
        raise TypeError(
            f"RomBuilderResult.rom_bytes must be bytes or bytearray, got {type(raw_bytes).__name__}"
        )
    norm_bytes = bytes(raw_bytes)
    if not norm_bytes:
        raise ValueError("RomBuilderResult.rom_bytes cannot be empty")
    computed_sha = hashlib.sha256(norm_bytes).hexdigest()
    declared_sha = _validate_sha256_optional(raw_sha, "RomBuilderResult.sha256")
    if declared_sha and declared_sha != computed_sha:
        raise ValueError(
            f"RomBuilderResult.sha256 {declared_sha!r} does not match rom_bytes "
            f"digest {computed_sha!r}"
        )
    return norm_bytes, computed_sha


@dataclass(frozen=True)
class RomBuilderResult:
    """Completed ROM build output returned by ``RomBuilderProvider.build()``."""

    provider_id: str
    rom_bytes: bytes
    sha256: str = ""
    action_kind: RomBuilderActionKind = "build"
    effective_features: tuple[str, ...] = ()
    checksum_report: ChecksumReport | None = None
    resolution: RomImageResolution | None = None
    write_constraints: FlashWriteConstraints = field(default_factory=FlashWriteConstraints)
    flash_budget: ResourceBudgetSummary | None = None
    ram_budget: ResourceBudgetSummary | None = None
    suggested_filename: str = ""
    manifest: Mapping[str, Any] = field(default_factory=lambda: _EMPTY_MAPPING)
    diagnostics: tuple[RomBuilderDiagnostic, ...] = ()

    def __post_init__(self) -> None:
        pid = _require_non_empty_str(self.provider_id, "RomBuilderResult.provider_id")
        norm_bytes, computed_sha = _validate_result_bytes_and_sha256(self.rom_bytes, self.sha256)
        if (
            not isinstance(self.action_kind, str)
            or self.action_kind not in VALID_ROM_BUILDER_ACTION_KINDS
        ):
            raise ValueError(
                f"RomBuilderResult.action_kind={self.action_kind!r} is invalid; "
                f"expected one of {sorted(VALID_ROM_BUILDER_ACTION_KINDS)}"
            )
        if self.checksum_report is not None:
            from nulz_studio_sdk.rom import ChecksumReport  # noqa: PLC0415

            if not isinstance(self.checksum_report, ChecksumReport):
                raise TypeError(
                    "RomBuilderResult.checksum_report must be ChecksumReport or None, "
                    f"got {type(self.checksum_report).__name__}"
                )
        if self.resolution is not None and not isinstance(self.resolution, RomImageResolution):
            raise TypeError(
                "RomBuilderResult.resolution must be RomImageResolution or None, "
                f"got {type(self.resolution).__name__}"
            )
        if not isinstance(self.write_constraints, FlashWriteConstraints):
            raise TypeError(
                "RomBuilderResult.write_constraints must be FlashWriteConstraints, "
                f"got {type(self.write_constraints).__name__}"
            )
        flash_budget = _validate_budget_optional(
            self.flash_budget, expected_space="flash", field_name="RomBuilderResult.flash_budget"
        )
        ram_budget = _validate_budget_optional(
            self.ram_budget, expected_space="ram", field_name="RomBuilderResult.ram_budget"
        )
        diagnostics = _validate_diagnostics(self.diagnostics, "RomBuilderResult.diagnostics")
        if flash_budget is not None and not flash_budget.fits:
            raise ValueError("RomBuilderResult cannot contain flash_budget with fits=False")
        if ram_budget is not None and not ram_budget.fits:
            raise ValueError("RomBuilderResult cannot contain ram_budget with fits=False")
        if any(diag.severity == "error" for diag in diagnostics):
            raise ValueError("RomBuilderResult cannot contain error diagnostics")
        object.__setattr__(self, "provider_id", pid)
        object.__setattr__(self, "rom_bytes", norm_bytes)
        object.__setattr__(self, "sha256", computed_sha)
        object.__setattr__(
            self,
            "effective_features",
            _validate_unique_str_tuple(
                self.effective_features, "RomBuilderResult.effective_features"
            ),
        )
        object.__setattr__(
            self, "suggested_filename", _validate_suggested_filename(self.suggested_filename)
        )
        object.__setattr__(
            self, "manifest", _freeze_mapping(self.manifest, "RomBuilderResult.manifest")
        )
        object.__setattr__(self, "diagnostics", diagnostics)


__all__ = [
    "RomBuilderInspection",
    "RomBuilderPlan",
    "RomBuilderProgress",
    "RomBuilderRequest",
    "RomBuilderResult",
]
