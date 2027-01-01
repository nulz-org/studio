"""Non-stock ROM resolution verification and declarative flash write-constraint checks."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from nulz_studio_sdk.rom_overlays import RomImageResolution

from nulz.flashing.types import (
    FlashCapabilities,
    FlashPreflightCheck,
    FlashPreflightReport,
    FlashWriteConstraints,
    FlashWriteMode,
    ProtectedWriteWindow,
)

if TYPE_CHECKING:
    from nulz.plugins.api import FlashProvider
    from nulz.rom.defs import RomDefinition, RomSupersession

NON_STOCK_MATCH_KINDS: frozenset[str] = frozenset({"calibration_variant", "patched", "superseded"})


@dataclass(frozen=True)
class WriteConstraintEvaluation:
    """Normalized outcome of calling optional ``FlashProvider.evaluate_write_constraints()``."""

    constraints: FlashWriteConstraints | None = None
    requires_full_write: bool = False
    reason: str = ""
    error: str = ""


def _format_blocked_windows(windows: tuple[ProtectedWriteWindow, ...]) -> str:
    parts: list[str] = []
    for win in windows:
        span = f"[0x{win.start:X}..0x{win.end:X})"
        if win.label and win.reason:
            parts.append(f"{win.label} {span} ({win.reason})")
        elif win.label:
            parts.append(f"{win.label} {span}")
        elif win.reason:
            parts.append(f"{span} ({win.reason})")
        else:
            parts.append(span)
    return ", ".join(parts)


def _resolution_size_matches(
    img: bytes,
    rom_definition: RomDefinition,
    resolution: RomImageResolution,
) -> bool:
    def_size = int(rom_definition.rom_id.file_size or 0)
    if def_size > 0 and len(img) != def_size:
        return False
    if resolution.base_definition is not None:
        base_rom_id = getattr(resolution.base_definition, "rom_id", None)
        base_size = int(getattr(base_rom_id, "file_size", 0) or 0)
        if base_size > 0 and len(img) != base_size:
            return False
    return True


def _resolution_anchors_match(
    rom_definition: RomDefinition,
    resolution: RomImageResolution,
) -> bool:
    res_xmlid = (resolution.resolved_xmlid or "").strip()
    def_xmlid = (rom_definition.rom_id.xmlid or "").strip()
    res_code_layout = (resolution.code_layout_id or "").strip()
    def_code_layout = (rom_definition.code_layout_id or "").strip()
    res_cs_layout = (resolution.checksum_layout_id or "").strip()
    def_cs_layout = (rom_definition.checksum_layout_id or "").strip()

    xmlid_ok = not res_xmlid or (bool(def_xmlid) and res_xmlid.upper() == def_xmlid.upper())
    code_ok = not res_code_layout or (
        bool(def_code_layout) and res_code_layout.lower() == def_code_layout.lower()
    )
    cs_ok = not res_cs_layout or (
        bool(def_cs_layout) and res_cs_layout.lower() == def_cs_layout.lower()
    )
    return xmlid_ok and code_ok and cs_ok and bool(res_xmlid or res_code_layout)


def is_resolution_verified_for_definition(
    img: bytes,
    rom_definition: RomDefinition,
    resolution: RomImageResolution | None,
) -> bool:
    """Return True when ``resolution`` verifies a non-stock ``rom_definition`` for ``img``."""
    if (
        not img
        or rom_definition.match_kind not in NON_STOCK_MATCH_KINDS
        or not isinstance(resolution, RomImageResolution)
        or resolution.match_kind != rom_definition.match_kind
    ):
        return False
    return _resolution_size_matches(img, rom_definition, resolution) and _resolution_anchors_match(
        rom_definition, resolution
    )


def evaluate_provider_write_constraints(  # noqa: PLR0913
    provider: FlashProvider,
    img: bytes,
    *,
    caps: FlashCapabilities,
    reference_image: bytes | bytearray | None = None,
    resolution: RomImageResolution | None = None,
    rom_definition: RomDefinition | None = None,
) -> WriteConstraintEvaluation:
    """Invoke optional ``provider.evaluate_write_constraints(...)`` fail-closed."""
    eval_fn = getattr(provider, "evaluate_write_constraints", None)
    if not callable(eval_fn) or not img:
        return WriteConstraintEvaluation()

    ref_bytes = bytes(reference_image) if reference_image is not None else None
    try:
        raw = eval_fn(
            img,
            reference_image=ref_bytes,
            resolution=resolution,
            rom_definition=rom_definition,
        )
    except Exception as exc:  # noqa: BLE001
        return WriteConstraintEvaluation(
            requires_full_write=True,
            error=f"Provider {provider.provider_id!r} evaluate_write_constraints() failed: {exc}",
        )

    if raw is None:
        return WriteConstraintEvaluation()
    if not isinstance(raw, FlashWriteConstraints):
        return WriteConstraintEvaluation(
            requires_full_write=True,
            error=(
                f"Provider {provider.provider_id!r} evaluate_write_constraints() must return "
                f"FlashWriteConstraints or None, got {type(raw).__name__}"
            ),
        )

    reasons: list[str] = []
    requires_full = bool(raw.requires_full_write)
    if requires_full:
        reasons.append(
            raw.full_write_reason
            or f"Provider {provider.provider_id!r} requires full flash write for this image."
        )
    if caps.cal_region_range is not None and raw.blocks_cal_region(caps.cal_region_range):
        cal_start, cal_end = caps.cal_region_range
        overlapping = tuple(
            win for win in raw.cal_only_blocked_windows if win.overlaps(cal_start, cal_end)
        )
        requires_full = True
        overlap_desc = _format_blocked_windows(overlapping)
        reasons.append(
            f"Protected window(s) {overlap_desc} intersect calibration region "
            f"[0x{cal_start:X}..0x{cal_end:X})."
        )
    return WriteConstraintEvaluation(
        constraints=raw,
        requires_full_write=requires_full,
        reason="; ".join(reasons),
    )


def aggregate_full_write_requirement(
    *,
    rom_id_mismatch: bool,
    rom_definition: RomDefinition | None,
    resolution: RomImageResolution | None,
    advisory_supersession: RomSupersession | None,
    constraint_eval: WriteConstraintEvaluation,
) -> tuple[bool, str]:
    """Combine all fail-closed full-write triggers into ``(requires_full_write, reason)``."""
    reasons: list[str] = []
    requires_full = False

    if rom_id_mismatch:
        requires_full = True
        if advisory_supersession is not None:
            reasons.append(
                f"Cross-flash supersession ({advisory_supersession.source} -> "
                f"{advisory_supersession.target}) requires full flash write."
            )
        else:
            reasons.append("ROM ID mismatch requires full flash write.")

    if advisory_supersession is not None and advisory_supersession.requires_full_write:
        requires_full = True
        if not rom_id_mismatch:
            reasons.append(
                f"Supersession ({advisory_supersession.source} -> "
                f"{advisory_supersession.target}) requires full flash write."
            )

    is_superseded_kind = (
        rom_definition is not None and rom_definition.match_kind == "superseded"
    ) or (resolution is not None and resolution.match_kind == "superseded")
    if is_superseded_kind:
        requires_full = True
        reasons.append(
            "Superseded ROM image requires full flash write "
            "(calibration-only / block writes are disallowed)."
        )

    if constraint_eval.requires_full_write:
        requires_full = True
        if constraint_eval.error:
            reasons.append(constraint_eval.error)
        elif constraint_eval.reason:
            reasons.append(constraint_eval.reason)

    return requires_full, "; ".join(reasons)


def write_mode_check_for_full_write(
    write_mode: FlashWriteMode,
    reason: str,
) -> FlashPreflightCheck:
    """Build the fail-closed ``write_mode`` preflight check when full write is required."""
    if write_mode != "full":
        return FlashPreflightCheck(
            code="write_mode",
            passed=False,
            blocking=True,
            detail=(
                f"Full flash write required (write_mode='full', got {write_mode!r}); "
                f"calibration-only / block writes are disallowed: {reason}"
            ),
        )
    return FlashPreflightCheck(
        code="write_mode",
        passed=True,
        blocking=True,
        detail=f"Full flash write enforced as required: {reason}",
    )


def evaluate_preflight_write_constraints(  # noqa: PLR0913
    provider: FlashProvider,
    img: bytes,
    *,
    caps: FlashCapabilities,
    is_recovery: bool,
    rom_id_mismatch: bool,
    rom_definition: RomDefinition | None,
    resolution: RomImageResolution | None,
    reference_image: bytes | bytearray | None,
    advisory_supersession: RomSupersession | None,
    write_mode: FlashWriteMode,
    existing_checks: list[FlashPreflightCheck],
) -> tuple[bool, str, FlashWriteConstraints | None, list[FlashPreflightCheck]]:
    """Evaluate provider write constraints and full-write gates for preflight."""
    if is_recovery:
        return False, "", None, []

    constraint_eval = evaluate_provider_write_constraints(
        provider,
        img,
        caps=caps,
        reference_image=reference_image,
        resolution=resolution,
        rom_definition=rom_definition,
    )
    extra_checks: list[FlashPreflightCheck] = []
    if constraint_eval.error:
        extra_checks.append(
            FlashPreflightCheck(
                code="write_constraints",
                passed=False,
                blocking=True,
                detail=constraint_eval.error,
            )
        )
    requires_full_write, full_write_reason = aggregate_full_write_requirement(
        rom_id_mismatch=rom_id_mismatch,
        rom_definition=rom_definition,
        resolution=resolution,
        advisory_supersession=advisory_supersession,
        constraint_eval=constraint_eval,
    )
    if requires_full_write and not any(c.code == "write_mode" for c in existing_checks):
        extra_checks.append(write_mode_check_for_full_write(write_mode, full_write_reason))
    return requires_full_write, full_write_reason, constraint_eval.constraints, extra_checks


def evaluate_post_readback_block_guard(  # noqa: PLR0913
    provider: FlashProvider,
    img: bytes,
    *,
    caps: FlashCapabilities,
    ecu_readback: bytes,
    resolution: RomImageResolution | None,
    rom_definition: RomDefinition | None,
    preflight: FlashPreflightReport | None,
) -> tuple[str | None, FlashPreflightReport | None]:
    """Re-check write constraints against live ECU readback strictly before erasing.

    Returns ``(None, updated_preflight)`` when block/cal-only write remains permitted (updating
    ``preflight.write_constraints`` with fresh post-readback constraints if returned), or
    ``(detail, updated_preflight)`` when the operation must fail closed before erase.
    """
    eval_res = evaluate_provider_write_constraints(
        provider,
        img,
        caps=caps,
        reference_image=ecu_readback,
        resolution=resolution,
        rom_definition=rom_definition,
    )
    if not eval_res.error and not eval_res.requires_full_write:
        if preflight is not None and eval_res.constraints is not None:
            return None, replace(preflight, write_constraints=eval_res.constraints)
        return None, preflight
    reason = (
        eval_res.error
        or eval_res.reason
        or "Live ECU readback requires full flash write; calibration-only write aborted."
    )
    check_code = "write_constraints" if eval_res.error else "write_mode"
    detail = (
        f"Post-readback write-constraint check failed: {reason}"
        if eval_res.error
        else (
            "Post-readback check requires write_mode='full' "
            "(calibration-only / block write aborted before erase; "
            f"never silently escalating to full write): {reason}"
        )
    )
    updated_preflight = preflight
    if preflight is not None:
        prev_reason = preflight.full_write_reason
        merged_reason = (
            f"{prev_reason}; {reason}" if prev_reason and reason not in prev_reason else reason
        )
        updated_preflight = replace(
            preflight,
            passed=False,
            checks=(
                *preflight.checks,
                FlashPreflightCheck(
                    code=check_code,
                    passed=False,
                    blocking=True,
                    detail=detail,
                ),
            ),
            requires_full_write=True,
            full_write_reason=merged_reason,
            write_constraints=(
                eval_res.constraints
                if eval_res.constraints is not None
                else preflight.write_constraints
            ),
        )
    return detail, updated_preflight


def _block_byte_range(
    caps: FlashCapabilities,
    image_len: int,
    block_index: int,
) -> tuple[int, int]:
    if caps.erase_blocks and 0 <= block_index < len(caps.erase_blocks):
        return caps.erase_blocks[block_index]
    start = block_index * caps.block_size
    return start, min(image_len, (block_index + 1) * caps.block_size)


def evaluate_planned_blocks_constraints(
    caps: FlashCapabilities,
    image_len: int,
    actual_blocks: tuple[int, ...],
    write_constraints: FlashWriteConstraints | None,
    *,
    preflight: FlashPreflightReport | None,
) -> tuple[str, FlashPreflightReport | None] | None:
    """Block ``write_blocks`` if any planned block overlaps ``cal_only_blocked_windows``."""
    if write_constraints is None or not write_constraints.cal_only_blocked_windows:
        return None
    overlapping_windows: list[ProtectedWriteWindow] = []
    overlapping_blocks: list[int] = []
    for blk in actual_blocks:
        b_start, b_end = _block_byte_range(caps, image_len, blk)
        if b_end <= b_start:
            continue
        blk_hits = [
            win
            for win in write_constraints.cal_only_blocked_windows
            if win.overlaps(b_start, b_end)
        ]
        if blk_hits:
            overlapping_blocks.append(blk)
            for win in blk_hits:
                if win not in overlapping_windows:
                    overlapping_windows.append(win)
    if not overlapping_windows:
        return None

    win_desc = _format_blocked_windows(tuple(overlapping_windows))
    blk_desc = ", ".join(str(b) for b in overlapping_blocks)
    reason = f"Planned block(s) [{blk_desc}] overlap protected window(s) {win_desc}."
    detail = (
        "Planned block write requires write_mode='full' "
        "(calibration-only / block write aborted before erase; "
        f"never silently escalating to full write): {reason}"
    )
    updated_preflight = preflight
    if preflight is not None:
        prev_reason = preflight.full_write_reason
        merged_reason = (
            f"{prev_reason}; {reason}" if prev_reason and reason not in prev_reason else reason
        )
        updated_preflight = replace(
            preflight,
            passed=False,
            checks=(
                *preflight.checks,
                FlashPreflightCheck(
                    code="write_mode",
                    passed=False,
                    blocking=True,
                    detail=detail,
                ),
            ),
            requires_full_write=True,
            full_write_reason=merged_reason,
            write_constraints=write_constraints,
        )
    return detail, updated_preflight


def check_preflight_full_write_mode(
    preflight: FlashPreflightReport | None,
    mode: FlashWriteMode,
) -> tuple[FlashWriteMode, str | None]:
    """Enforce preflight ``requires_full_write`` / ``rom_id_mismatch`` without silent escalation."""
    if preflight is not None and (preflight.rom_id_mismatch or preflight.requires_full_write):
        if mode != "full":
            reason = (
                preflight.full_write_reason
                or "Full flash write is required; calibration-only / block writes are disallowed."
            )
            return mode, reason
        return "full", None
    return mode, None


__all__ = [
    "NON_STOCK_MATCH_KINDS",
    "WriteConstraintEvaluation",
    "aggregate_full_write_requirement",
    "check_preflight_full_write_mode",
    "evaluate_planned_blocks_constraints",
    "evaluate_post_readback_block_guard",
    "evaluate_preflight_write_constraints",
    "evaluate_provider_write_constraints",
    "is_resolution_verified_for_definition",
    "write_mode_check_for_full_write",
]
