"""Advisory ROM supersession lookup, formatting, and cross-flash check helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from nulz.flashing.types import (
    FlashEcuIdentity,
    FlashPolicy,
    FlashPreflightCheck,
    FlashWriteMode,
)
from nulz.rom.defs import RomDefinition, RomSupersession, find_supersession, rom_ids_compatible

if TYPE_CHECKING:
    from collections.abc import Mapping


def resolve_advisory_supersession(
    supersessions: Mapping[str, RomSupersession] | None,
    ecu_rom_id: str,
    *,
    image_rom_id: str = "",
    rom_definition: RomDefinition | None = None,
    part_prefixes: tuple[str, ...] = (),
) -> RomSupersession | None:
    """Look up an advisory ``RomSupersession`` entry for ``ecu_rom_id -> target``."""
    if supersessions is None or not supersessions or not ecu_rom_id:
        return None
    candidates: list[str] = []
    for cand in (
        rom_definition.rom_id.xmlid if rom_definition is not None else "",
        image_rom_id,
        rom_definition.rom_id.ecu_id if rom_definition is not None else "",
    ):
        cleaned = (cand or "").strip()
        if cleaned and cleaned not in candidates:
            candidates.append(cleaned)
    for target_cand in candidates:
        matched = find_supersession(
            supersessions, ecu_rom_id, target_cand, part_prefixes=part_prefixes
        )
        if matched is not None:
            return matched
    return None


def format_advisory_supersession(entry: RomSupersession) -> str:
    """Format an informational compatibility note for a known ``source -> target`` pair."""
    parts = [f"Known transition: {entry.source} -> {entry.target} ({entry.kind})"]
    if entry.trim_scope:
        parts.append(f"Trim: {entry.trim_scope}")
    if entry.tcm_pairing_note:
        parts.append(f"TCM pairing: {entry.tcm_pairing_note}")
    if entry.notes:
        parts.append(f"Notes: {entry.notes}")
    if entry.evidence:
        parts.append(f"Evidence: {entry.evidence}")
    return "; ".join(parts) + "."


def format_unknown_cross_flash_warning(ecu_rom_id: str, target_rom_id: str) -> str:
    """Format a clear warning for a cross-flash pair absent from the compatibility catalog."""
    return (
        f"ECU ROM ID ({ecu_rom_id}) differs from target image ({target_rom_id}), "
        "and this transition is not listed in the compatibility catalog. "
        "Proceed only if the target software is compatible with this ECU hardware."
    )


def check_expected_ecu_rom_id(
    ecu_rom_id: str,
    expected_ecu_rom_id: str,
    *,
    part_prefixes: tuple[str, ...] = (),
) -> FlashPreflightCheck | None:
    """Verify that the live ECU ROM ID matches the confirmed ``expected_ecu_rom_id``."""
    expected = (expected_ecu_rom_id or "").strip()
    if not expected:
        return None
    if not ecu_rom_id:
        return FlashPreflightCheck(
            code="rom_id_match",
            passed=False,
            blocking=True,
            detail=(
                "Live ECU did not report a ROM/ECU identifier "
                f"(confirmed ECU ROM ID was {expected!r}); "
                "re-identify ECU and confirm again."
            ),
        )
    if not rom_ids_compatible(ecu_rom_id, expected, part_prefixes=part_prefixes):
        return FlashPreflightCheck(
            code="rom_id_match",
            passed=False,
            blocking=True,
            detail=(
                f"Live ECU ROM ID {ecu_rom_id!r} does not match confirmed ECU ROM ID "
                f"{expected!r}; re-identify ECU and confirm again."
            ),
        )
    return None


def _write_mode_check_for_mismatch(
    ecu_label: str,
    target_label: str,
    write_mode: FlashWriteMode,
) -> FlashPreflightCheck:
    if write_mode != "full":
        return FlashPreflightCheck(
            code="write_mode",
            passed=False,
            blocking=True,
            detail=(
                f"Cross-flash ({ecu_label} -> {target_label}) requires write_mode='full' "
                f"(got {write_mode!r}); calibration-only / block writes are disallowed on "
                "ROM ID mismatch."
            ),
        )
    return FlashPreflightCheck(
        code="write_mode",
        passed=True,
        blocking=True,
        detail=f"Full flash write enforced for cross-flash ({ecu_label} -> {target_label}).",
    )


def evaluate_missing_rom_definition_checks(
    image_rom_id: str,
    ident: FlashEcuIdentity | None,
    *,
    eff_policy: FlashPolicy,
    write_mode: FlashWriteMode,
) -> tuple[str, RomSupersession | None, bool, list[FlashPreflightCheck]]:
    """Evaluate ROM ID checks when no ``RomDefinition`` was supplied."""
    if not eff_policy.allow_rom_id_mismatch:
        return (
            image_rom_id,
            None,
            False,
            [
                FlashPreflightCheck(
                    code="rom_id_match",
                    passed=False,
                    blocking=True,
                    detail=(
                        "ROM ID match required, but no RomDefinition was supplied "
                        "(fail-closed; load a definition or disable require_rom_id_match)."
                    ),
                )
            ],
        )
    ecu_label = (ident.rom_id or ident.ecu_id) if ident is not None else "ECU"
    return (
        image_rom_id,
        None,
        True,
        [
            FlashPreflightCheck(
                code="rom_id_match",
                passed=True,
                blocking=True,
                detail="No RomDefinition supplied; proceeding under allow_rom_id_mismatch=True.",
            ),
            FlashPreflightCheck(
                code="rom_supersession",
                passed=False,
                blocking=False,
                detail="No RomDefinition supplied; target ROM ID cannot be verified against ECU.",
            ),
            _write_mode_check_for_mismatch(ecu_label or "ECU", "unknown", write_mode),
        ],
    )


def evaluate_missing_ecu_rom_id_checks(
    image_rom_id: str,
    target_label: str,
    *,
    eff_policy: FlashPolicy,
    write_mode: FlashWriteMode,
) -> tuple[str, RomSupersession | None, bool, list[FlashPreflightCheck]]:
    """Evaluate ROM ID checks when the ECU did not report a ROM/ECU identifier."""
    if not eff_policy.allow_rom_id_mismatch:
        return (
            image_rom_id,
            None,
            False,
            [
                FlashPreflightCheck(
                    code="rom_id_match",
                    passed=False,
                    blocking=True,
                    detail=(
                        "ROM ID match required, but ECU did not report a ROM/ECU identifier "
                        "(fail-closed)."
                    ),
                )
            ],
        )
    return (
        image_rom_id,
        None,
        True,
        [
            FlashPreflightCheck(
                code="rom_id_match",
                passed=True,
                blocking=True,
                detail=(
                    "ECU did not report a ROM/ECU identifier; "
                    "proceeding under allow_rom_id_mismatch=True."
                ),
            ),
            FlashPreflightCheck(
                code="rom_supersession",
                passed=False,
                blocking=False,
                detail="ECU did not report a ROM/ECU identifier; verify hardware compatibility.",
            ),
            _write_mode_check_for_mismatch("ECU", target_label, write_mode),
        ],
    )


def evaluate_rom_id_mismatch_checks(
    ecu_rom_id: str,
    target_label: str,
    matched_sup: RomSupersession | None,
    *,
    eff_policy: FlashPolicy,
    write_mode: FlashWriteMode,
) -> list[FlashPreflightCheck]:
    """Evaluate cross-flash authorization, advisory notes, and full-write enforcement."""
    if not eff_policy.allow_rom_id_mismatch:
        hint = (
            f" ({format_advisory_supersession(matched_sup)})"
            if matched_sup is not None
            else " (not listed in compatibility catalog)"
        )
        return [
            FlashPreflightCheck(
                code="rom_id_match",
                passed=False,
                blocking=True,
                detail=(
                    f"ECU ROM ID {ecu_rom_id!r} does not match target image {target_label!r}"
                    f"{hint}. Set allow_rom_id_mismatch=True to authorize cross-flashing."
                ),
            )
        ]

    advisory_check = (
        FlashPreflightCheck(
            code="rom_supersession",
            passed=True,
            blocking=False,
            detail=format_advisory_supersession(matched_sup),
        )
        if matched_sup is not None
        else FlashPreflightCheck(
            code="rom_supersession",
            passed=False,
            blocking=False,
            detail=format_unknown_cross_flash_warning(ecu_rom_id, target_label),
        )
    )
    return [
        FlashPreflightCheck(
            code="rom_id_match",
            passed=True,
            blocking=True,
            detail=(
                f"Cross-flash authorized ({ecu_rom_id} -> {target_label}; "
                "allow_rom_id_mismatch=True)."
            ),
        ),
        advisory_check,
        _write_mode_check_for_mismatch(ecu_rom_id, target_label, write_mode),
    ]


__all__ = [
    "check_expected_ecu_rom_id",
    "evaluate_missing_ecu_rom_id_checks",
    "evaluate_missing_rom_definition_checks",
    "evaluate_rom_id_mismatch_checks",
    "format_advisory_supersession",
    "format_unknown_cross_flash_warning",
    "resolve_advisory_supersession",
]
