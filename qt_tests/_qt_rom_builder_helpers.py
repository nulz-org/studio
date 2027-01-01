"""Synthetic SDK 1.6 RomBuilderProvider fixtures for headless Qt tests."""

from __future__ import annotations

import hashlib
import threading
from typing import TYPE_CHECKING, Any

from nulz_studio_sdk.flashing import FlashWriteConstraints, ProtectedWriteWindow
from nulz_studio_sdk.rom import ChecksumDomainStatus, ChecksumReport
from nulz_studio_sdk.rom_builder import (
    ExcludedAddressRange,
    MemoryAllocationSpan,
    MemoryWindowSpec,
    ResourceBudgetSummary,
    RomBuilderCancelledError,
    RomBuilderCapabilities,
    RomBuilderDiagnostic,
    RomBuilderFeatureFitHint,
    RomBuilderFeatureOptionChoice,
    RomBuilderFeatureOptionSpec,
    RomBuilderFeatureSpec,
    RomBuilderInspection,
    RomBuilderPlan,
    RomBuilderProgress,
    RomBuilderRequest,
    RomBuilderResult,
)
from nulz_studio_sdk.rom_overlays import (
    OverlayTableSpec,
    RomDefinitionOverlay,
    RomFeatureInfo,
    RomImageResolution,
)
from nulz_studio_sdk.rom_supersession import RomSupersession

if TYPE_CHECKING:
    from collections.abc import Callable

SYNTH_ROM_SIZE = 512
TAG_STOCK_ROOMY = b"SRM1"
TAG_STOCK_TIGHT = b"STG1"
TAG_CAL_VARIANT = b"SCV1"
TAG_PATCHED_BH = b"SPB1"
TAG_LEGACY_PATCH = b"SLG1"
TAG_UNQUALIFIED = b"SUQ1"
TAG_SUPERSEDED = b"SSP1"
TAG_TARGET_STOCK = b"STS2"
TAG_BUILT_MAGIC = b"SBLT"


def make_synth_image(tag: bytes, *, fill: int = 0xAA, internal_id: bytes = b"SBLD01") -> bytes:
    buf = bytearray([fill] * SYNTH_ROM_SIZE)
    padded_id = internal_id[:6].ljust(6, b" ")
    buf[0:6] = padded_id
    buf[0x90:0x96] = padded_id
    buf[0x10 : 0x10 + len(tag)] = tag
    return bytes(buf)


def target_base_image_bytes() -> bytes:
    return make_synth_image(TAG_TARGET_STOCK, fill=0x55, internal_id=b"SBLD02")


def _roomy_windows() -> tuple[tuple[MemoryWindowSpec, ...], tuple[MemoryWindowSpec, ...]]:
    flash_wins = (
        MemoryWindowSpec(
            window_id="flash_main",
            start=0x080000,
            end=0x090000,
            label="Main Free Flash",
            space="flash",
            in_cal_region=False,
            audited=True,
            excluded_ranges=(
                ExcludedAddressRange(
                    start=0x08F000,
                    end=0x08F400,
                    reason="Reserved checksum footer",
                ),
            ),
        ),
    )
    ram_wins = (
        MemoryWindowSpec(
            window_id="ram_main",
            start=0xFFFF8000,
            end=0xFFFF9000,
            label="Main Free RAM",
            space="ram",
            in_cal_region=False,
            audited=True,
        ),
    )
    return flash_wins, ram_wins


def _tight_windows() -> tuple[tuple[MemoryWindowSpec, ...], tuple[MemoryWindowSpec, ...]]:
    flash_wins = (
        MemoryWindowSpec(
            window_id="flash_cal_win",
            start=0x008200,
            end=0x00A200,
            label="Lower Cal Window",
            space="flash",
            in_cal_region=True,
            audited=True,
            excluded_ranges=(
                ExcludedAddressRange(
                    start=0x009000,
                    end=0x009200,
                    reason="Factory calibration anchor",
                ),
            ),
        ),
        MemoryWindowSpec(
            window_id="flash_upper_win",
            start=0x07C000,
            end=0x07D000,
            label="Upper Code Window",
            space="flash",
            in_cal_region=False,
            audited=True,
        ),
    )
    ram_wins = (
        MemoryWindowSpec(
            window_id="ram_audited",
            start=0xFFFF9000,
            end=0xFFFF9400,
            label="Audited RAM",
            space="ram",
            in_cal_region=False,
            audited=True,
        ),
        MemoryWindowSpec(
            window_id="ram_unaudited",
            start=0xFFFF9800,
            end=0xFFFF9C00,
            label="Extended RAM",
            space="ram",
            in_cal_region=False,
            audited=False,
        ),
    )
    return flash_wins, ram_wins


def _default_features(*, installed: tuple[str, ...] = ()) -> tuple[RomBuilderFeatureSpec, ...]:
    inst = set(installed)
    return (
        RomBuilderFeatureSpec(
            feature_id="core_hooks",
            label="Core Hook Runtime",
            category="Core",
            description="Base trampoline hooks required by modular features.",
            installed="core_hooks" in inst,
            estimated_flash_bytes=1024,
            estimated_ram_bytes=64,
            hardware_verified=True,
        ),
        RomBuilderFeatureSpec(
            feature_id="map_switch",
            label="Map Switching",
            category="Calibration",
            description="Switchable multi-map calibration bank.",
            requires=("core_hooks",),
            conflicts_with=("alt_scheduler",),
            installed="map_switch" in inst,
            estimated_flash_bytes=3072,
            estimated_ram_bytes=128,
            hardware_verified=True,
        ),
        RomBuilderFeatureSpec(
            feature_id="alt_scheduler",
            label="Alternate Scheduler",
            category="Experimental",
            description="Alternative scheduler incompatible with Map Switching.",
            requires=("core_hooks",),
            conflicts_with=("map_switch",),
            installed="alt_scheduler" in inst,
            estimated_flash_bytes=2048,
            estimated_ram_bytes=96,
            hardware_verified=False,
        ),
        RomBuilderFeatureSpec(
            feature_id="live_tuning",
            label="Live RAM Tuning",
            category="Live Tuning",
            description="RAM-backed live calibration pool.",
            requires=("core_hooks",),
            installed="live_tuning" in inst,
            estimated_flash_bytes=2048,
            estimated_ram_bytes=512,
            hardware_verified=True,
            options=(
                RomBuilderFeatureOptionSpec(
                    option_id="pool_size",
                    label="RAM Pool Size",
                    kind="choice",
                    default=512,
                    description="Size of dynamic live-tuning RAM pool.",
                    choices=(
                        RomBuilderFeatureOptionChoice(value=256, label="256 B"),
                        RomBuilderFeatureOptionChoice(value=512, label="512 B"),
                        RomBuilderFeatureOptionChoice(value=1024, label="1024 B"),
                    ),
                ),
                RomBuilderFeatureOptionSpec(
                    option_id="safe_boot",
                    label="Safe Boot Guard",
                    kind="bool",
                    default=True,
                    description=(
                        "Reverts automatically to stock ROM tables on ECU power loss "
                        "or watchdog reset."
                    ),
                ),
            ),
        ),
        RomBuilderFeatureSpec(
            feature_id="huge_atomic",
            label="Atomic Branch Bundle",
            category="Experimental",
            description="Requires a single large contiguous branch block.",
            requires=("core_hooks",),
            installed="huge_atomic" in inst,
            estimated_flash_bytes=4096,
            estimated_ram_bytes=64,
            hardware_verified=False,
        ),
        RomBuilderFeatureSpec(
            feature_id="overflow_pack",
            label="Oversized Telemetry Pack",
            category="Telemetry",
            description="Exceeds Flash capacity on tight layouts.",
            requires=("core_hooks",),
            installed="overflow_pack" in inst,
            estimated_flash_bytes=20000,
            estimated_ram_bytes=128,
            hardware_verified=True,
        ),
    )


class SyntheticRomBuilderProvider:
    """Deterministic SDK 1.6 RomBuilderProvider covering every studio#164 scenario."""

    provider_id = "synth.rom_builder"
    display_name = "Synthetic Custom ROM Builder"
    priority = 10

    def __init__(self) -> None:
        self.plan_requests: list[RomBuilderRequest] = []
        self.build_requests: list[RomBuilderRequest] = []
        self.plan_gate: Callable[[RomBuilderRequest], None] | None = None
        self.build_gate: Callable[[Callable[[], bool] | None], None] | None = None
        self._target_base_sha = hashlib.sha256(target_base_image_bytes()).hexdigest()

    def capabilities(self) -> RomBuilderCapabilities:
        return RomBuilderCapabilities(
            supports_plan=True,
            supports_build=True,
            supports_rebuild=True,
            supports_rollback_to_stock=True,
            supports_superseded_upgrade=True,
            supports_feature_options=True,
            supports_patch_settings_transfer=False,
            supported_match_kinds=(
                "known_stock",
                "calibration_variant",
                "patched",
                "superseded",
            ),
        )

    def inspect(  # noqa: PLR0911
        self,
        image: bytes,
        /,
        *,
        resolution: RomImageResolution | None = None,
        base_definition: Any = None,
    ) -> RomBuilderInspection | None:
        del resolution, base_definition
        if len(image) != SYNTH_ROM_SIZE:
            return None
        tag = image[0x10:0x14]
        sha = hashlib.sha256(image).hexdigest()
        if tag == TAG_LEGACY_PATCH:
            return RomBuilderInspection(
                provider_id=self.provider_id,
                supported=False,
                resolution=RomImageResolution(
                    match_kind="patched",
                    code_layout_id="legacy_no_hdr",
                    checksum_layout_id="cs_synth",
                    base_xmlid="SBLD01",
                ),
                source_sha256=sha,
                image_size=len(image),
                rom_id="SBLD01",
                code_layout_id="legacy_no_hdr",
                checksum_layout_id="cs_synth",
                unsupported_reason=(
                    "Legacy patched ROM lacks a verifiable build header and cannot be safely "
                    "rolled back. Provide a clean stock .bin image instead."
                ),
                diagnostics=(
                    RomBuilderDiagnostic(
                        code="legacy_patch_no_header",
                        message="No structured build-header record found in image.",
                        severity="error",
                    ),
                ),
            )
        if tag == TAG_UNQUALIFIED:
            return RomBuilderInspection(
                provider_id=self.provider_id,
                supported=False,
                resolution=RomImageResolution(
                    match_kind="known_stock",
                    code_layout_id="unqualified_layout_x",
                    checksum_layout_id="cs_synth",
                    base_xmlid="SBLD99",
                ),
                source_sha256=sha,
                image_size=len(image),
                rom_id="SBLD99",
                code_layout_id="unqualified_layout_x",
                checksum_layout_id="cs_synth",
                unsupported_reason=(
                    "Layout unqualified_layout_x is not qualified for Custom ROM Builder."
                ),
                diagnostics=(
                    RomBuilderDiagnostic(
                        code="unqualified_layout",
                        message="Free flash/RAM windows have not been audited for this layout.",
                        severity="error",
                    ),
                ),
            )

        if tag == TAG_STOCK_ROOMY:
            f_wins, r_wins = _roomy_windows()
            return RomBuilderInspection(
                provider_id=self.provider_id,
                supported=True,
                resolution=RomImageResolution(
                    match_kind="known_stock",
                    code_layout_id="roomy_single_win",
                    checksum_layout_id="cs_synth",
                    base_xmlid="SBLD01",
                ),
                source_sha256=sha,
                image_size=len(image),
                rom_id="SBLD01",
                code_layout_id="roomy_single_win",
                checksum_layout_id="cs_synth",
                features=_default_features(),
                flash_windows=f_wins,
                ram_windows=r_wins,
                available_patch_pack_version="1.6.0",
            )

        if tag == TAG_STOCK_TIGHT:
            f_wins, r_wins = _tight_windows()
            return RomBuilderInspection(
                provider_id=self.provider_id,
                supported=True,
                resolution=RomImageResolution(
                    match_kind="known_stock",
                    code_layout_id="tight_dual_win",
                    checksum_layout_id="cs_synth",
                    base_xmlid="SBLD01",
                ),
                source_sha256=sha,
                image_size=len(image),
                rom_id="SBLD01",
                code_layout_id="tight_dual_win",
                checksum_layout_id="cs_synth",
                features=_default_features(),
                flash_windows=f_wins,
                ram_windows=r_wins,
                available_patch_pack_version="1.6.0",
            )

        if tag == TAG_CAL_VARIANT:
            f_wins, r_wins = _roomy_windows()
            return RomBuilderInspection(
                provider_id=self.provider_id,
                supported=True,
                resolution=RomImageResolution(
                    match_kind="calibration_variant",
                    code_layout_id="roomy_single_win",
                    checksum_layout_id="cs_synth",
                    base_xmlid="SBLD01",
                ),
                source_sha256=sha,
                image_size=len(image),
                rom_id="SBLD01_CAL",
                code_layout_id="roomy_single_win",
                checksum_layout_id="cs_synth",
                features=_default_features(),
                flash_windows=f_wins,
                ram_windows=r_wins,
            )

        if tag == TAG_PATCHED_BH:
            f_wins, r_wins = _tight_windows()
            return RomBuilderInspection(
                provider_id=self.provider_id,
                supported=True,
                resolution=RomImageResolution(
                    match_kind="patched",
                    code_layout_id="tight_dual_win",
                    checksum_layout_id="cs_synth",
                    base_xmlid="SBLD01",
                ),
                source_sha256=sha,
                image_size=len(image),
                rom_id="SBLD01",
                code_layout_id="tight_dual_win",
                checksum_layout_id="cs_synth",
                features=_default_features(installed=("core_hooks", "map_switch")),
                flash_windows=f_wins,
                ram_windows=r_wins,
                can_rebuild_in_place=True,
                patch_format="build_header_v1",
                installed_patch_pack_version="1.5.0",
                available_patch_pack_version="1.6.0",
            )

        if tag == TAG_SUPERSEDED:
            f_wins, r_wins = _roomy_windows()
            sup = RomSupersession(
                source="SBLD01",
                target="SBLD02",
                kind="factory-update",
                mcu="SYNTH-MCU",
                flash_size=SYNTH_ROM_SIZE,
                splice_offset=0x0080,
                requires_full_write=True,
                trim_scope="All trims",
                tcm_pairing_note="Verify TCM calibration compatibility before full flash.",
            )
            return RomBuilderInspection(
                provider_id=self.provider_id,
                supported=True,
                resolution=RomImageResolution(
                    match_kind="superseded",
                    code_layout_id="roomy_single_win",
                    checksum_layout_id="cs_synth",
                    base_xmlid="SBLD02",
                ),
                source_sha256=sha,
                image_size=len(image),
                rom_id="SBLD01",
                code_layout_id="roomy_single_win",
                checksum_layout_id="cs_synth",
                features=_default_features(),
                flash_windows=f_wins,
                ram_windows=r_wins,
                supersession=sup,
                requires_target_base_image=True,
                details={"expected_target_base_sha256": self._target_base_sha},
            )
        return None

    def plan(
        self,
        image: bytes,
        request: RomBuilderRequest,
        /,
        *,
        resolution: RomImageResolution | None = None,
        base_definition: Any = None,
    ) -> RomBuilderPlan:
        self.plan_requests.append(request)
        if self.plan_gate is not None:
            self.plan_gate(request)
        insp = self.inspect(image, resolution=resolution, base_definition=base_definition)
        assert insp is not None and insp.supported
        tight = insp.code_layout_id == "tight_dual_win"
        sel = list(request.selected_features)
        auto_deps: list[str] = []
        if any(f != "core_hooks" for f in sel) and "core_hooks" not in sel:
            sel.insert(0, "core_hooks")
            auto_deps.append("core_hooks")
        eff = tuple(sel)
        installed = set(insp.installed_features)
        added = tuple(f for f in eff if f not in installed)
        removed = tuple(f for f in insp.installed_features if f not in eff)
        kept = tuple(f for f in eff if f in installed)

        if insp.supersession is not None:
            action_kind = "superseded_upgrade"
        elif installed and not eff:
            action_kind = "rollback_to_stock"
        elif installed:
            action_kind = "rebuild"
        else:
            action_kind = "build"

        # Build allocations across flash & RAM windows
        f_wins = insp.flash_windows
        r_wins = insp.ram_windows
        f_allocs: list[MemoryAllocationSpan] = []
        r_allocs: list[MemoryAllocationSpan] = []

        if tight:
            cur_lo = f_wins[0].start
            cur_hi = f_wins[1].start
            if "core_hooks" in eff:
                f_allocs.append(
                    MemoryAllocationSpan(
                        window_id="flash_upper_win",
                        start=cur_hi,
                        end=cur_hi + 1024,
                        feature_id="core_hooks",
                        label="Core Hooks",
                    )
                )
                cur_hi += 1024
            if "map_switch" in eff:
                f_allocs.append(
                    MemoryAllocationSpan(
                        window_id="flash_cal_win",
                        start=cur_lo,
                        end=cur_lo + 3072,
                        feature_id="map_switch",
                        label="Map Switching",
                    )
                )
                cur_lo += 3072
            if "alt_scheduler" in eff:
                f_allocs.append(
                    MemoryAllocationSpan(
                        window_id="flash_cal_win",
                        start=cur_lo,
                        end=cur_lo + 2048,
                        feature_id="alt_scheduler",
                        label="Alt Scheduler",
                    )
                )
                cur_lo += 2048
            if "live_tuning" in eff:
                f_allocs.append(
                    MemoryAllocationSpan(
                        window_id="flash_upper_win",
                        start=cur_hi,
                        end=cur_hi + 2048,
                        feature_id="live_tuning",
                        label="Live Tuning",
                    )
                )
                cur_hi += 2048
        else:
            cur_f = f_wins[0].start
            for fid, size, lbl in (
                ("core_hooks", 1024, "Core Hooks"),
                ("map_switch", 3072, "Map Switching"),
                ("alt_scheduler", 2048, "Alt Scheduler"),
                ("live_tuning", 2048, "Live Tuning"),
                ("huge_atomic", 4096, "Atomic Branch"),
            ):
                if fid in eff:
                    f_allocs.append(
                        MemoryAllocationSpan(
                            window_id="flash_main",
                            start=cur_f,
                            end=cur_f + size,
                            feature_id=fid,
                            label=lbl,
                            atomic_group="bra_group_a" if fid == "huge_atomic" else "",
                        )
                    )
                    cur_f += size

        ram_cur = r_wins[0].start
        for fid, size, lbl in (
            ("core_hooks", 64, "Core State"),
            ("map_switch", 128, "Map State"),
            ("alt_scheduler", 96, "Sched State"),
        ):
            if fid in eff:
                r_allocs.append(
                    MemoryAllocationSpan(
                        window_id=r_wins[0].window_id,
                        start=ram_cur,
                        end=ram_cur + size,
                        feature_id=fid,
                        label=lbl,
                        kind="ram",
                    )
                )
                ram_cur += size
        if "live_tuning" in eff:
            pool_sz = int(request.feature_options.get("live_tuning", {}).get("pool_size", 512))
            pool_win = r_wins[1] if tight and len(r_wins) > 1 else r_wins[0]
            r_start = pool_win.start if pool_win != r_wins[0] else ram_cur
            r_allocs.append(
                MemoryAllocationSpan(
                    window_id=pool_win.window_id,
                    start=r_start,
                    end=r_start + pool_sz,
                    feature_id="live_tuning",
                    label="Live RAM Pool",
                    kind="ram_pool",
                )
            )

        frag_blocked = tight and "huge_atomic" in eff
        overflow_hit = "overflow_pack" in eff
        if frag_blocked:
            flash_budget = ResourceBudgetSummary(
                space="flash",
                windows=f_wins,
                allocations=tuple(f_allocs),
                fits=False,
                fragmentation_blocked=True,
                largest_free_gap_bytes=3072,
                unplaced_unit_label="bra_group_atomic",
                unplaced_unit_bytes=4096,
            )
        elif overflow_hit:
            flash_budget = ResourceBudgetSummary(
                space="flash",
                windows=f_wins,
                allocations=tuple(f_allocs),
                fits=False,
                overflow_bytes=12288,
                unplaced_unit_label="Oversized Telemetry Pack",
                unplaced_unit_bytes=20000,
            )
        else:
            flash_budget = ResourceBudgetSummary(
                space="flash",
                windows=f_wins,
                allocations=tuple(f_allocs),
                fits=True,
            )

        ram_budget = ResourceBudgetSummary(
            space="ram",
            windows=r_wins,
            allocations=tuple(r_allocs),
            fits=True,
        )

        # Write constraints: full write required if cal window occupied or superseded
        cal_occupied = any(a.window_id == "flash_cal_win" for a in f_allocs)
        if insp.supersession is not None:
            wc = FlashWriteConstraints(
                requires_full_write=True,
                full_write_reason=(
                    f"Superseded upgrade {insp.supersession.source} -> {insp.supersession.target} "
                    "requires Full Write."
                ),
                flash_command_hint="Full Write",
            )
        elif cal_occupied:
            wc = FlashWriteConstraints(
                requires_full_write=True,
                full_write_reason=(
                    "Custom code occupies Lower Cal Window [0x008200..0x00A200); "
                    "calibration-only write is blocked."
                ),
                cal_only_blocked_windows=(
                    ProtectedWriteWindow(
                        start=0x008200,
                        end=0x00A200,
                        label="Lower Cal Window",
                        reason="Custom patch code in calibration region",
                    ),
                ),
                flash_command_hint="Full Write",
            )
        else:
            wc = FlashWriteConstraints()

        fit_hints: dict[str, RomBuilderFeatureFitHint] = {}
        if tight:
            fit_hints["huge_atomic"] = RomBuilderFeatureFitHint(
                feature_id="huge_atomic",
                fits=False,
                reason="Atomic branch bundle needs 4,096 contiguous bytes.",
                required_flash_bytes=4096,
                fragmentation_blocked=True,
            )
        fit_hints["overflow_pack"] = RomBuilderFeatureFitHint(
            feature_id="overflow_pack",
            fits=False,
            reason="Exceeds remaining Flash window capacity.",
            required_flash_bytes=20000,
            overflow_flash_bytes=12288,
        )

        diags: list[RomBuilderDiagnostic] = []
        req_sup_confirm = False
        req_target_base = False
        if insp.supersession is not None:
            if not request.confirm_superseded:
                req_sup_confirm = True
                diags.append(
                    RomBuilderDiagnostic(
                        code="superseded_confirmation_required",
                        message="Confirm superseded ROM upgrade before building.",
                        severity="warning",
                    )
                )
            if request.target_base_image is None:
                req_target_base = True
                diags.append(
                    RomBuilderDiagnostic(
                        code="target_base_required",
                        message="Select verified target stock .bin image.",
                        severity="warning",
                    )
                )
            elif hashlib.sha256(request.target_base_image).hexdigest() != self._target_base_sha:
                req_target_base = True
                diags.append(
                    RomBuilderDiagnostic(
                        code="invalid_target_base_image",
                        message="Target base image digest does not match expected stock ROM.",
                        severity="error",
                    )
                )

        if frag_blocked:
            diags.append(
                RomBuilderDiagnostic(
                    code="fragmentation_blocked",
                    message="Atomic branch group cannot be split across non-contiguous windows.",
                    severity="error",
                )
            )
        if overflow_hit:
            diags.append(
                RomBuilderDiagnostic(
                    code="budget_exceeded",
                    message="Flash budget exceeded by 12,288 bytes.",
                    severity="error",
                )
            )

        valid = (
            flash_budget.fits
            and ram_budget.fits
            and not req_sup_confirm
            and not req_target_base
            and not any(d.severity == "error" for d in diags)
        )
        return RomBuilderPlan(
            provider_id=self.provider_id,
            valid=valid,
            action_kind=action_kind,  # type: ignore[arg-type]
            effective_features=eff,
            added_features=added,
            removed_features=removed,
            kept_features=kept,
            auto_enabled_dependencies=tuple(auto_deps),
            flash_budget=flash_budget,
            ram_budget=ram_budget,
            write_constraints=wc,
            feature_fit_hints=fit_hints,
            diagnostics=tuple(diags),
            calibration_mode=request.calibration_mode,
            requires_superseded_confirmation=req_sup_confirm,
            requires_target_base_image=req_target_base,
        )

    def build(
        self,
        image: bytes,
        request: RomBuilderRequest,
        /,
        *,
        resolution: RomImageResolution | None = None,
        base_definition: Any = None,
        on_progress: Callable[[RomBuilderProgress], None] | None = None,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> RomBuilderResult:
        self.build_requests.append(request)
        if on_progress is not None:
            on_progress(
                RomBuilderProgress(
                    stage="planning",
                    fraction=0.25,
                    message="Allocating feature windows...",
                    step_index=1,
                    step_total=3,
                )
            )
        if self.build_gate is not None:
            self.build_gate(is_cancelled)
        if is_cancelled is not None and is_cancelled():
            raise RomBuilderCancelledError("Cancelled during allocation")

        plan = self.plan(image, request, resolution=resolution, base_definition=base_definition)
        if on_progress is not None:
            on_progress(
                RomBuilderProgress(
                    stage="patching",
                    fraction=0.7,
                    message="Applying patches and recalculating checksums...",
                    step_index=2,
                    step_total=3,
                )
            )
        if is_cancelled is not None and is_cancelled():
            raise RomBuilderCancelledError("Cancelled during patching")

        out = bytearray(
            request.target_base_image if request.target_base_image is not None else image
        )
        if request.target_base_image is not None:
            # Preserve bootloader prefix [0x0000..0x0080) from source image
            out[0:0x80] = image[0:0x80]
        if plan.effective_features:
            out[0x1E0:0x1E4] = TAG_BUILT_MAGIC
            out[0x1E4] = len(plan.effective_features) & 0xFF
        else:
            out[0x1E0:0x1E5] = b"\x00" * 5
        built_bytes = bytes(out)

        match_kind = (
            "superseded"
            if plan.action_kind == "superseded_upgrade"
            else ("patched" if plan.effective_features else "known_stock")
        )
        overlay = (
            RomDefinitionOverlay(
                detected_features=tuple(
                    RomFeatureInfo(id=fid, label=fid.replace("_", " ").title(), source="synth")
                    for fid in plan.effective_features
                ),
                added_tables=(
                    OverlayTableSpec.from_dict(
                        {
                            "id": "custom_switch_tbl",
                            "type": "2D",
                            "name": "Custom Feature Table",
                            "category": "Custom",
                            "description": "Synthesized overlay table",
                            "address": 0x0080,
                            "storage_type": "uint8",
                            "endian": "big",
                            "size_x": 4,
                            "size_y": 1,
                            "scaling": {
                                "name": "raw",
                                "units": "raw",
                                "expression": "x",
                                "to_raw": "x",
                                "format": "0",
                            },
                        },
                        feature_id=plan.effective_features[0],
                    ),
                ),
            )
            if plan.effective_features
            else None
        )
        out_res = RomImageResolution(
            match_kind=match_kind,  # type: ignore[arg-type]
            code_layout_id="tight_dual_win"
            if image[0x10:0x14] in {TAG_STOCK_TIGHT, TAG_PATCHED_BH}
            else "roomy_single_win",
            checksum_layout_id="cs_synth",
            base_xmlid="SBLD02" if match_kind == "superseded" else "SBLD01",
            overlay=overlay,
            details=(
                {"tcm_pairing_note": "Verify TCM calibration compatibility before full flash."}
                if match_kind == "superseded"
                else {}
            ),
        )
        if on_progress is not None:
            on_progress(
                RomBuilderProgress(
                    stage="complete",
                    fraction=1.0,
                    message="Build complete",
                    step_index=3,
                    step_total=3,
                )
            )
        if plan.action_kind == "rollback_to_stock":
            sugg_name = "SBLD01_stock.bin"
        elif plan.action_kind == "superseded_upgrade":
            sugg_name = "SBLD02_custom.bin" if plan.effective_features else "SBLD02_upgrade.bin"
        else:
            sugg_name = "SBLD01_custom.bin"
        return RomBuilderResult(
            provider_id=self.provider_id,
            rom_bytes=built_bytes,
            action_kind=plan.action_kind,
            effective_features=plan.effective_features,
            checksum_report=ChecksumReport(
                layout_key="cs_synth",
                domains=(ChecksumDomainStatus("main", "sum16", 0, 1, 1),),
            ),
            resolution=out_res,
            write_constraints=plan.write_constraints,
            flash_budget=plan.flash_budget,
            ram_budget=plan.ram_budget,
            suggested_filename=sugg_name,
        )


def make_slow_then_fast_plan_gate() -> tuple[
    Callable[[RomBuilderRequest], None],
    threading.Event,
    threading.Event,
]:
    """Return a plan_gate that blocks the first plan call until released."""
    first_entered = threading.Event()
    release_first = threading.Event()
    lock = threading.Lock()
    state = {"count": 0}

    def _gate(_req: RomBuilderRequest) -> None:
        with lock:
            state["count"] += 1
            idx = state["count"]
        if idx == 2:
            # Block the 2nd plan (first user toggle after initial auto-plan)
            first_entered.set()
            release_first.wait(timeout=3.0)

    return _gate, first_entered, release_first
