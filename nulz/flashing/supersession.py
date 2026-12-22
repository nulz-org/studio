"""Stage A declared ROM supersession policy validation for ECU flashing."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

from nulz.flashing.types import (
    FlashCapabilities,
    FlashEcuIdentity,
    FlashPolicy,
    FlashPreflightCheck,
    FlashWriteMode,
)
from nulz.rom.defs import RomDefinition, RomSupersession, find_supersession

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping


def _parse_identity_key32(ident: FlashEcuIdentity | None) -> tuple[int | None, str]:
    if ident is None or not ident.extra:
        return None, ""
    parsed: list[tuple[str, int]] = []
    for key_name in ("key32", "key32_5fe0"):
        raw = ident.extra.get(key_name)
        if raw is None or not str(raw).strip():
            continue
        try:
            val = int(str(raw).strip(), 0)
        except ValueError as exc:
            return None, f"invalid {key_name} value {raw!r}: {exc}"
        if not (0 <= val <= 0xFFFFFFFF):
            return None, f"{key_name} value {raw!r} out of 32-bit unsigned range"
        parsed.append((key_name, val))
    if not parsed:
        return None, ""
    first_name, first_val = parsed[0]
    for other_name, other_val in parsed[1:]:
        if other_val != first_val:
            msg = (
                f"conflicting ECU key32 metadata: {first_name}=0x{first_val:08X} != "
                f"{other_name}=0x{other_val:08X}"
            )
            return None, msg
    return first_val, ""


def _resolve_supersession_for_target(
    supersessions: Mapping[str, RomSupersession] | None,
    ecu_rom_id: str,
    *,
    image_rom_id: str,
    rom_definition: RomDefinition | None,
    part_prefixes: tuple[str, ...] = (),
) -> RomSupersession | None:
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


def _format_supersession_detail(entry: RomSupersession) -> str:
    parts = [
        f"Declared supersession {entry.source} -> {entry.target} ({entry.kind})",
        f"splice=0x{entry.splice_offset:X}",
        (
            f"bootloader=[0x{entry.bootloader_hash_start:X}..0x{entry.bootloader_hash_end:X}) "
            f"({len(entry.allowed_bootloader_sha256)} hash(es))"
        ),
    ]
    if entry.trim_scope:
        parts.append(f"trim_scope={entry.trim_scope}")
    if entry.tcm_pairing_note:
        parts.append(f"tcm_pairing={entry.tcm_pairing_note}")
    return "; ".join(parts) + "."


def _validate_supersession_geometry(
    matched_sup: RomSupersession,
    img: bytes,
    ident: FlashEcuIdentity | None,
    caps: FlashCapabilities,
) -> list[str]:
    issues: list[str] = []
    if ident is not None and ident.in_bootloader:
        issues.append(
            "ECU is in low-ROM bootloader mode; ROM supersession requires normal "
            "application identity"
        )
    if matched_sup.flash_size <= 0:
        issues.append("supersession entry must declare positive flash_size")
    elif len(img) != matched_sup.flash_size:
        issues.append(f"image size {len(img)} != supersession flash_size {matched_sup.flash_size}")
    if (
        ident is not None
        and ident.rom_size > 0
        and matched_sup.flash_size > 0
        and ident.rom_size != matched_sup.flash_size
    ):
        issues.append(
            f"ECU ROM size {ident.rom_size} != supersession flash_size {matched_sup.flash_size}"
        )
    if not matched_sup.allowed_bootloader_sha256:
        issues.append("supersession entry has empty allowed_bootloader_sha256 (fail-closed)")
    if matched_sup.bootloader_hash_end <= matched_sup.bootloader_hash_start or (
        matched_sup.flash_size > 0 and matched_sup.bootloader_hash_end > matched_sup.flash_size
    ):
        issues.append(
            f"invalid bootloader hash bounds [0x{matched_sup.bootloader_hash_start:X}.."
            f"0x{matched_sup.bootloader_hash_end:X})"
        )
    if matched_sup.splice_offset <= 0 or (
        matched_sup.flash_size > 0 and matched_sup.splice_offset > matched_sup.flash_size
    ):
        issues.append(
            "supersession entry requires valid positive splice_offset "
            f"(got 0x{matched_sup.splice_offset:X})"
        )
    if (
        matched_sup.splice_offset > 0
        and matched_sup.bootloader_hash_end > matched_sup.splice_offset
    ):
        issues.append(
            f"bootloader_hash_end (0x{matched_sup.bootloader_hash_end:X}) exceeds "
            f"splice_offset (0x{matched_sup.splice_offset:X})"
        )
    if caps.protected_prefix_bytes > 0 and matched_sup.splice_offset < caps.protected_prefix_bytes:
        issues.append(
            f"supersession splice_offset (0x{matched_sup.splice_offset:X}) is smaller than "
            f"provider protected_prefix_bytes (0x{caps.protected_prefix_bytes:X})"
        )
    return issues


def _validate_supersession_policy(  # noqa: PLR0913
    matched_sup: RomSupersession,
    img: bytes,
    *,
    ident: FlashEcuIdentity | None,
    caps: FlashCapabilities,
    eff_policy: FlashPolicy,
    write_mode: FlashWriteMode,
) -> list[str]:
    issues = _validate_supersession_geometry(matched_sup, img, ident, caps)
    if matched_sup.requires_full_write and write_mode != "full":
        issues.append(
            f"supersession {matched_sup.source} -> {matched_sup.target} requires "
            f"write_mode='full' (got {write_mode!r})"
        )
    if not eff_policy.require_readback_backup:
        issues.append(
            "supersession requires require_readback_backup=True for Stage B "
            "bootloader verification and prefix splice"
        )
    if matched_sup.required_key32:
        actual_key32, key_err = _parse_identity_key32(ident)
        if key_err:
            issues.append(f"invalid ECU key32 metadata: {key_err}")
        elif actual_key32 is None:
            issues.append(
                "ECU identity missing required 32-bit key ('key32'/'key32_5fe0') for supersession"
            )
        elif actual_key32 not in matched_sup.required_key32:
            allowed_keys = ", ".join(f"0x{k:08X}" for k in matched_sup.required_key32)
            issues.append(
                f"ECU key32 0x{actual_key32:08X} not in allowed supersession keys ({allowed_keys})"
            )
    return issues


def evaluate_supersession_mismatch(  # noqa: PLR0913
    ecu_rom_id: str,
    target_label: str,
    matched_sup: RomSupersession | None,
    img: bytes,
    *,
    ident: FlashEcuIdentity | None,
    caps: FlashCapabilities,
    eff_policy: FlashPolicy,
    is_recovery: bool,
    write_mode: FlashWriteMode,
) -> tuple[RomSupersession | None, list[FlashPreflightCheck]]:
    """Evaluate Stage A declared supersession checks when ECU and image ROM IDs differ."""
    if not eff_policy.allow_declared_supersession:
        hint = (
            f" (declared supersession {matched_sup.source} -> {matched_sup.target} exists, "
            "but allow_declared_supersession is disabled)"
            if matched_sup is not None
            else ""
        )
        return None, [
            FlashPreflightCheck(
                code="rom_id_match",
                passed=False,
                blocking=True,
                detail=(
                    f"ECU ROM ID {ecu_rom_id!r} does not match target image {target_label!r}{hint}."
                ),
            )
        ]
    if is_recovery:
        return None, [
            FlashPreflightCheck(
                code="rom_id_match",
                passed=False,
                blocking=True,
                detail=(
                    f"ECU ROM ID {ecu_rom_id!r} does not match recovery image {target_label!r}; "
                    "ROM supersession is not permitted during recovery."
                ),
            ),
            FlashPreflightCheck(
                code="rom_supersession",
                passed=False,
                blocking=True,
                detail="Declared ROM supersession is forbidden during recovery operations.",
            ),
        ]
    if matched_sup is None:
        return None, [
            FlashPreflightCheck(
                code="rom_id_match",
                passed=False,
                blocking=True,
                detail=(
                    f"ECU ROM ID {ecu_rom_id!r} does not match target image "
                    f"{target_label!r}, and no declared supersession permits this transition."
                ),
            ),
            FlashPreflightCheck(
                code="rom_supersession",
                passed=False,
                blocking=True,
                detail=(
                    f"No declared supersession found for {ecu_rom_id!r} -> "
                    f"{target_label!r} (fail-closed)."
                ),
            ),
        ]

    sup_issues = _validate_supersession_policy(
        matched_sup,
        img,
        ident=ident,
        caps=caps,
        eff_policy=eff_policy,
        write_mode=write_mode,
    )
    if sup_issues:
        return None, [
            FlashPreflightCheck(
                code="rom_id_match",
                passed=False,
                blocking=True,
                detail=(
                    f"ECU ROM ID {ecu_rom_id!r} -> {target_label!r} "
                    "supersession blocked by Stage A policy."
                ),
            ),
            FlashPreflightCheck(
                code="rom_supersession",
                passed=False,
                blocking=True,
                detail="; ".join(sup_issues),
            ),
        ]
    return matched_sup, [
        FlashPreflightCheck(
            code="rom_id_match",
            passed=True,
            blocking=True,
            detail=(
                f"ROM ID supersession authorized ({matched_sup.source} -> "
                f"{matched_sup.target}; ECU {ecu_rom_id})."
            ),
        ),
        FlashPreflightCheck(
            code="rom_supersession",
            passed=True,
            blocking=True,
            detail=_format_supersession_detail(matched_sup),
        ),
    ]


def evaluate_supersession_stage_b(  # noqa: PLR0913
    active_sup: RomSupersession,
    img: bytes,
    img_sha: str,
    ecu_readback: bytes | None,
    *,
    require_checksum: bool,
    verify_checksum_fn: Callable[[bytes, int], tuple[bool, str]],
) -> tuple[bytes, str, str, str | None]:
    """Enforce Stage B bootloader hash verification and in-memory prefix splice.

    Returns ``(effective_img, effective_sha, supersession_note, abort_error)``.
    """
    if ecu_readback is None or len(ecu_readback) != active_sup.flash_size:
        actual_sz = len(ecu_readback) if ecu_readback is not None else 0
        err_msg = (
            f"supersession Stage B aborted before erase: backup size {actual_sz} "
            f"!= expected flash_size {active_sup.flash_size}"
        )
        return img, img_sha, "", err_msg

    bl_slice = ecu_readback[active_sup.bootloader_hash_start : active_sup.bootloader_hash_end]
    actual_bl_sha = hashlib.sha256(bl_slice).hexdigest().lower()
    if actual_bl_sha not in active_sup.allowed_bootloader_sha256:
        err_msg = (
            f"supersession Stage B aborted before erase: ECU bootloader SHA-256 "
            f"{actual_bl_sha} over [0x{active_sup.bootloader_hash_start:X}.."
            f"0x{active_sup.bootloader_hash_end:X}) is not in allowed_bootloader_sha256 "
            f"for {active_sup.source} -> {active_sup.target}"
        )
        return img, img_sha, "", err_msg

    splice_off = active_sup.splice_offset
    if img[:splice_off] == ecu_readback[:splice_off]:
        note = (
            f"Supersession {active_sup.source} -> {active_sup.target}: "
            f"pre-spliced prefix 0x0..0x{splice_off:X} verified against ECU backup."
        )
        return img, img_sha, note, None

    effective_img = ecu_readback[:splice_off] + img[splice_off:]
    effective_sha = hashlib.sha256(effective_img).hexdigest()
    if require_checksum:
        cs_ok, cs_detail = verify_checksum_fn(effective_img, splice_off)
        if not cs_ok:
            err_msg = (
                "supersession Stage B aborted before erase: post-splice checksum "
                f"verification failed ({cs_detail})"
            )
            return effective_img, effective_sha, "", err_msg
    note = (
        f"Supersession {active_sup.source} -> {active_sup.target}: "
        f"spliced ECU prefix 0x0..0x{splice_off:X} in memory."
    )
    return effective_img, effective_sha, note, None


__all__ = [
    "evaluate_supersession_mismatch",
    "evaluate_supersession_stage_b",
]
