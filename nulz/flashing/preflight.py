"""Fail-closed flashing preflight gate evaluation."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz.flashing.constraints import (
    NON_STOCK_MATCH_KINDS,
    evaluate_preflight_write_constraints,
    is_resolution_verified_for_definition,
)
from nulz.flashing.helpers import (
    _check_backup_dir_writable,
    _extract_embedded_rom_id,
    _format_size,
    _ids_compatible,
    _probe_battery_voltage,
    _probe_ecu_identity,
    _sha256_hex,
    _validate_erase_blocks,
    _verify_writable_image_checksums,
    provider_capabilities,
)
from nulz.flashing.supersession import (
    check_expected_ecu_rom_id,
    evaluate_missing_ecu_rom_id_checks,
    evaluate_missing_rom_definition_checks,
    evaluate_rom_id_mismatch_checks,
    resolve_advisory_supersession,
)
from nulz.flashing.types import (
    FlashCapabilities,
    FlashEcuIdentity,
    FlashOperation,
    FlashPolicy,
    FlashPreflightCheck,
    FlashPreflightReport,
    FlashWriteMode,
    expected_confirmation_token,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from nulz_studio_sdk.rom_overlays import RomImageResolution

    from nulz.plugins.api import FlashProvider
    from nulz.rom.checksums import ChecksumRegistry, ChecksumReport
    from nulz.rom.defs import RomDefinition, RomSupersession


def _check_image_and_provider(  # noqa: PLR0913
    provider: FlashProvider,
    caps: FlashCapabilities,
    img: bytes,
    *,
    img_sha: str,
    eff_policy: FlashPolicy,
    operation: FlashOperation,
) -> list[FlashPreflightCheck]:
    checks: list[FlashPreflightCheck] = []
    is_recovery = operation == "recovery"
    real_write = not eff_policy.dry_run

    # 1. Image non-empty
    checks.append(
        FlashPreflightCheck(
            code="image_non_empty",
            passed=bool(img),
            blocking=True,
            detail=(
                f"Image loaded ({_format_size(len(img))}, SHA-256: {img_sha[:12]})."
                if img
                else "Target ROM image is empty."
            ),
        )
    )

    # 2. Provider write / recovery support & valid block geometry
    capable = caps.supports_recovery if is_recovery else caps.supports_write
    checks.append(
        FlashPreflightCheck(
            code="provider_write_capable",
            passed=capable,
            blocking=True,
            detail=(
                f"Provider {provider.provider_id!r} supports {operation}."
                if capable
                else f"Provider {provider.provider_id!r} does not support {operation}."
            ),
        )
    )
    if caps.erase_blocks:
        try:
            _validate_erase_blocks(
                caps.erase_blocks,
                expected_size=len(img) if img else None,
                require_contiguous=bool(img),
            )
        except ValueError as exc:
            checks.append(
                FlashPreflightCheck(
                    code="block_size_valid",
                    passed=False,
                    blocking=True,
                    detail=f"Provider declared invalid erase_blocks geometry: {exc}",
                )
            )
    elif caps.block_size <= 0:
        checks.append(
            FlashPreflightCheck(
                code="block_size_valid",
                passed=False,
                blocking=True,
                detail=f"Provider declared invalid erase block_size={caps.block_size}.",
            )
        )
    if (
        (not is_recovery)
        and eff_policy.require_readback_backup
        and real_write
        and not caps.supports_read
    ):
        checks.append(
            FlashPreflightCheck(
                code="readback_capable",
                passed=False,
                blocking=True,
                detail=(
                    f"Automatic readback backup is required, but provider {provider.provider_id!r} "
                    "does not support ROM read."
                ),
            )
        )
    if eff_policy.verify_after_write and real_write and not caps.supports_verify:
        checks.append(
            FlashPreflightCheck(
                code="verify_capable",
                passed=False,
                blocking=True,
                detail=(
                    f"Post-write verification is required, but provider {provider.provider_id!r} "
                    "does not support ROM verify."
                ),
            )
        )
    return checks


def _check_policy_gates(
    provider: FlashProvider,
    caps: FlashCapabilities,
    eff_policy: FlashPolicy,
) -> list[FlashPreflightCheck]:
    real_write = not eff_policy.dry_run
    checks: list[FlashPreflightCheck] = []

    # 3. Read-only mode gate
    if real_write and eff_policy.read_only:
        checks.append(
            FlashPreflightCheck(
                code="read_only_mode",
                passed=False,
                blocking=True,
                detail="Read-only mode is active; disable read-only mode to allow ECU write.",
            )
        )
    else:
        checks.append(
            FlashPreflightCheck(
                code="read_only_mode",
                passed=True,
                blocking=True,
                detail=(
                    "Dry-run simulation active (no ECU flash modification)."
                    if eff_policy.dry_run
                    else "Read-only lock explicitly unlocked."
                ),
            )
        )

    # 4. Hardware qualification gate
    if (
        real_write
        and (not caps.write_hardware_qualified)
        and (not eff_policy.allow_unqualified_write)
    ):
        checks.append(
            FlashPreflightCheck(
                code="hardware_qualification",
                passed=False,
                blocking=True,
                detail=(
                    f"Provider {provider.provider_id!r} write path is not yet bench hardware "
                    "qualified (fail-closed)."
                ),
            )
        )
    else:
        checks.append(
            FlashPreflightCheck(
                code="hardware_qualification",
                passed=True,
                blocking=True,
                detail=(
                    "Provider write path is hardware-qualified."
                    if caps.write_hardware_qualified
                    else (
                        "Dry-run allowed on non-qualified provider."
                        if eff_policy.dry_run
                        else "Bench qualification override enabled by policy."
                    )
                ),
            )
        )
    return checks


def _check_identity_and_size(  # noqa: PLR0913
    provider: FlashProvider,
    connection: Any,  # noqa: ANN401
    caps: FlashCapabilities,
    img: bytes,
    *,
    rom_definition: RomDefinition | None,
    eff_policy: FlashPolicy,
    is_recovery: bool,
    ecu_identity: FlashEcuIdentity | None,
) -> tuple[FlashEcuIdentity | None, list[FlashPreflightCheck]]:
    checks: list[FlashPreflightCheck] = []
    ident = ecu_identity
    id_err = ""
    if ident is None:
        ident, id_err = _probe_ecu_identity(provider, connection)

    # 5. ECU identity probe
    if id_err:
        checks.append(
            FlashPreflightCheck(
                code="ecu_identify",
                passed=False,
                blocking=not is_recovery,
                detail=f"Failed to identify ECU: {id_err}",
            )
        )
    elif ident is not None:
        size_str = f", {_format_size(ident.rom_size)}" if ident.rom_size > 0 else ""
        v_str = f", VBAT {ident.battery_voltage:.2f} V" if ident.battery_voltage is not None else ""
        mode_str = " [LOW-ROM BOOTLOADER]" if ident.in_bootloader else ""
        checks.append(
            FlashPreflightCheck(
                code="ecu_identify",
                passed=True,
                blocking=True,
                detail=(
                    f"ECU identified: {ident.display_id} "
                    f"({ident.mcu or 'unknown MCU'}{size_str}{v_str}){mode_str}."
                ),
            )
        )
        if (not is_recovery) and ident.in_bootloader:
            checks.append(
                FlashPreflightCheck(
                    code="ecu_mode",
                    passed=False,
                    blocking=True,
                    detail="ECU is in bootloader mode; use Recover ECU instead of normal write.",
                )
            )
    else:
        checks.append(
            FlashPreflightCheck(
                code="ecu_identify",
                passed=False,
                blocking=False,
                detail="Provider did not report ECU identity metadata.",
            )
        )

    # 6. Image size match
    size_issues: list[str] = []
    if eff_policy.require_size_match and img:
        if ident is not None and ident.rom_size > 0 and len(img) != ident.rom_size:
            size_issues.append(f"image size {len(img)} != ECU ROM size {ident.rom_size}")
        if caps.expected_rom_sizes and len(img) not in caps.expected_rom_sizes:
            allowed = ", ".join(str(s) for s in caps.expected_rom_sizes)
            size_issues.append(f"image size {len(img)} not in provider expected sizes ({allowed})")
        if (
            rom_definition is not None
            and rom_definition.rom_id.file_size > 0
            and len(img) != rom_definition.rom_id.file_size
        ):
            size_issues.append(
                f"image size {len(img)} != definition file_size {rom_definition.rom_id.file_size}"
            )
    checks.append(
        FlashPreflightCheck(
            code="image_size_match",
            passed=not size_issues,
            blocking=True,
            detail=(
                "; ".join(size_issues)
                if size_issues
                else f"Image size ({_format_size(len(img))}) matches target constraints."
            ),
        )
    )
    return ident, checks


def _evaluate_rom_id_against_definition(  # noqa: PLR0913
    img: bytes,
    rom_definition: RomDefinition | None,
    ident: FlashEcuIdentity | None,
    *,
    image_rom_id: str,
    def_matches_image: bool,
    resolution_verified: bool,
    ecu_rom_id: str,
    caps: FlashCapabilities,
    eff_policy: FlashPolicy,
    supersessions: Mapping[str, RomSupersession] | None,
    write_mode: FlashWriteMode,
) -> tuple[str, RomSupersession | None, bool, list[FlashPreflightCheck]]:
    if rom_definition is None:
        return evaluate_missing_rom_definition_checks(
            image_rom_id, ident, eff_policy=eff_policy, write_mode=write_mode
        )

    if not img or (not def_matches_image and not resolution_verified):
        expected_id = (
            rom_definition.rom_id.internal_id_string
            or rom_definition.rom_id.internal_id_hex
            or rom_definition.rom_id.xmlid
        )
        res_note = (
            " (no matching verified RomImageResolution supplied)"
            if img and rom_definition.match_kind in NON_STOCK_MATCH_KINDS
            else ""
        )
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
                        "Target image does not match ROM definition "
                        f"{rom_definition.rom_id.xmlid!r} "
                        f"(expected embedded ID {expected_id!r}, found {image_rom_id!r})"
                        f"{res_note}."
                    ),
                )
            ],
        )

    if not def_matches_image and not image_rom_id:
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
                        f"Target {rom_definition.match_kind} image has no readable embedded "
                        f"ROM ID for definition {rom_definition.rom_id.xmlid!r}."
                    ),
                )
            ],
        )

    target_label = (
        image_rom_id if not def_matches_image else (image_rom_id or rom_definition.rom_id.xmlid)
    )
    if not ecu_rom_id:
        return evaluate_missing_ecu_rom_id_checks(
            image_rom_id, target_label, eff_policy=eff_policy, write_mode=write_mode
        )

    if def_matches_image:
        id_compatible = (
            _ids_compatible(ecu_rom_id, image_rom_id, part_prefixes=caps.ecu_part_prefixes)
            or _ids_compatible(
                ecu_rom_id, rom_definition.rom_id.xmlid, part_prefixes=caps.ecu_part_prefixes
            )
            or (
                bool(rom_definition.rom_id.ecu_id)
                and _ids_compatible(
                    ecu_rom_id, rom_definition.rom_id.ecu_id, part_prefixes=caps.ecu_part_prefixes
                )
            )
        )
    else:
        id_compatible = _ids_compatible(
            ecu_rom_id, image_rom_id, part_prefixes=caps.ecu_part_prefixes
        )

    if id_compatible:
        if def_matches_image:
            label = ecu_rom_id or image_rom_id or rom_definition.rom_id.xmlid
            match_detail = f"ROM ID match verified ({label})."
        else:
            match_detail = (
                f"ROM ID match verified ({ecu_rom_id}; "
                f"{rom_definition.match_kind} via {rom_definition.rom_id.xmlid})."
            )
        return (
            image_rom_id,
            None,
            False,
            [
                FlashPreflightCheck(
                    code="rom_id_match",
                    passed=True,
                    blocking=True,
                    detail=match_detail,
                )
            ],
        )

    matched_sup = resolve_advisory_supersession(
        supersessions,
        ecu_rom_id,
        image_rom_id=image_rom_id,
        rom_definition=rom_definition if def_matches_image else None,
        part_prefixes=caps.ecu_part_prefixes,
    )
    mismatch_checks = evaluate_rom_id_mismatch_checks(
        ecu_rom_id,
        target_label,
        matched_sup,
        eff_policy=eff_policy,
        write_mode=write_mode,
    )
    return image_rom_id, matched_sup, True, mismatch_checks


def _check_rom_id_and_supersession(  # noqa: PLR0913
    img: bytes,
    rom_definition: RomDefinition | None,
    ident: FlashEcuIdentity | None,
    *,
    caps: FlashCapabilities,
    eff_policy: FlashPolicy,
    is_recovery: bool,
    supersessions: Mapping[str, RomSupersession] | None,
    write_mode: FlashWriteMode,
    resolution: RomImageResolution | None = None,
) -> tuple[str, RomSupersession | None, bool, list[FlashPreflightCheck]]:
    image_rom_id = ""
    def_matches_image = False
    resolution_verified = False
    if rom_definition is not None and img:
        def_matches_image = bool(rom_definition.match_image(img))
        resolution_verified = is_resolution_verified_for_definition(img, rom_definition, resolution)
        embedded = _extract_embedded_rom_id(img, rom_definition)
        image_rom_id = (embedded or rom_definition.rom_id.xmlid) if def_matches_image else embedded

    expected_ecu_id = eff_policy.expected_ecu_rom_id.strip()
    # Recovery (bootloader restore) never requires a matching ROM ID or supersession entry.
    if is_recovery or not (
        eff_policy.require_rom_id_match or eff_policy.allow_rom_id_mismatch or expected_ecu_id
    ):
        return image_rom_id, None, False, []

    ecu_rom_id = (ident.rom_id or ident.ecu_id) if ident is not None else ""
    toctou_fail = check_expected_ecu_rom_id(
        ecu_rom_id,
        expected_ecu_id,
        part_prefixes=caps.ecu_part_prefixes,
    )
    if toctou_fail is not None:
        return image_rom_id, None, bool(ecu_rom_id), [toctou_fail]
    if not (eff_policy.require_rom_id_match or eff_policy.allow_rom_id_mismatch):
        return image_rom_id, None, False, []

    return _evaluate_rom_id_against_definition(
        img,
        rom_definition,
        ident,
        image_rom_id=image_rom_id,
        def_matches_image=def_matches_image,
        resolution_verified=resolution_verified,
        ecu_rom_id=ecu_rom_id,
        caps=caps,
        eff_policy=eff_policy,
        supersessions=supersessions,
        write_mode=write_mode,
    )


def _check_backup_dir_option(backup_dir: object) -> FlashPreflightCheck:
    if backup_dir is None or (isinstance(backup_dir, str) and not backup_dir.strip()):
        return FlashPreflightCheck(
            code="backup_dir_ready",
            passed=False,
            blocking=True,
            detail="Automatic readback backup is required, but backup_dir is not configured.",
        )
    if not isinstance(backup_dir, (Path, str)):
        return FlashPreflightCheck(
            code="backup_dir_ready",
            passed=False,
            blocking=True,
            detail=f"Invalid backup_dir type: {type(backup_dir).__name__}.",
        )
    ok_dir, dir_detail = _check_backup_dir_writable(backup_dir)
    return FlashPreflightCheck(
        code="backup_dir_ready",
        passed=ok_dir,
        blocking=True,
        detail=dir_detail,
    )


def _check_battery_and_backup_dir(
    provider: FlashProvider,
    connection: Any,  # noqa: ANN401
    ident: FlashEcuIdentity | None,
    eff_policy: FlashPolicy,
    *,
    is_recovery: bool,
) -> tuple[float | None, list[FlashPreflightCheck]]:
    checks: list[FlashPreflightCheck] = []
    real_write = not eff_policy.dry_run

    # 9. Battery voltage check
    vbatt, vbatt_err = _probe_battery_voltage(provider, connection, ident)
    if vbatt is not None:
        in_range = eff_policy.min_battery_voltage <= vbatt <= eff_policy.max_battery_voltage
        bounds = f"[{eff_policy.min_battery_voltage:.1f}, {eff_policy.max_battery_voltage:.1f}] V."
        detail = (
            f"Battery voltage {vbatt:.2f} V within {bounds}"
            if in_range
            else f"Battery voltage {vbatt:.2f} V outside safe range {bounds}"
        )
        checks.append(
            FlashPreflightCheck(
                code="battery_voltage",
                passed=in_range,
                blocking=True,
                detail=detail,
            )
        )
    elif vbatt_err:
        checks.append(
            FlashPreflightCheck(
                code="battery_voltage",
                passed=False,
                blocking=real_write,
                detail=f"Battery voltage probe error ({vbatt_err}); blocking live write.",
            )
        )
    else:
        checks.append(
            FlashPreflightCheck(
                code="battery_voltage",
                passed=False,
                blocking=False,
                detail="Adapter does not report battery voltage; verify stable >= 12.0 V supply.",
            )
        )

    # 10. Automatic readback backup directory check
    if (not is_recovery) and eff_policy.require_readback_backup and real_write:
        checks.append(_check_backup_dir_option(eff_policy.backup_dir))
    return vbatt, checks


def _check_operator_confirmation(  # noqa: PLR0913
    ident: FlashEcuIdentity | None,
    image_rom_id: str,
    img_sha: str,
    *,
    operation: FlashOperation,
    eff_policy: FlashPolicy,
    confirmed: bool,
    confirm_token: str,
    advisory_supersession: RomSupersession | None = None,
) -> tuple[str, FlashPreflightCheck]:
    token_ecu = ident.display_id if ident is not None else (image_rom_id or "ECU")
    sup_pair = (
        advisory_supersession
        if eff_policy.bind_supersession_in_token and advisory_supersession is not None
        else None
    )
    exp_token = expected_confirmation_token(
        token_ecu,
        img_sha,
        operation=operation,
        supersession_pair=sup_pair,
    )
    if eff_policy.dry_run:
        return exp_token, FlashPreflightCheck(
            code="operator_confirmation",
            passed=True,
            blocking=True,
            detail=f"Dry-run mode (live write would require token {exp_token!r}).",
        )
    if eff_policy.require_confirmation_token:
        token_ok = bool(confirmed) and ((confirm_token or "").strip().upper() == exp_token)
        confirm_detail = (
            f"Explicit operator confirmation verified ({exp_token})."
            if token_ok
            else (
                "Explicit operator confirmation required: "
                f"set confirmed=True and token {exp_token!r}."
            )
        )
    else:
        token_ok = bool(confirmed)
        confirm_detail = (
            "Explicit operator confirmation verified."
            if token_ok
            else "Explicit operator confirmation required: set confirmed=True."
        )
    return exp_token, FlashPreflightCheck(
        code="operator_confirmation",
        passed=token_ok,
        blocking=True,
        detail=confirm_detail,
    )


def evaluate_preflight(  # noqa: PLR0913
    provider: FlashProvider,
    connection: Any,  # noqa: ANN401
    image: bytes | bytearray,
    *,
    checksum_registry: ChecksumRegistry | None = None,
    rom_definition: RomDefinition | None = None,
    resolution: RomImageResolution | None = None,
    reference_image: bytes | bytearray | None = None,
    policy: FlashPolicy | None = None,
    confirmed: bool = False,
    confirm_token: str = "",
    operation: FlashOperation = "write",
    checksum_verifier: Callable[[bytes], ChecksumReport | bool] | None = None,
    ecu_identity: FlashEcuIdentity | None = None,
    supersessions: Mapping[str, RomSupersession] | None = None,
    write_mode: FlashWriteMode = "block",
) -> FlashPreflightReport:
    """Evaluate every fail-closed preflight safety gate without touching ECU flash."""
    eff_policy = policy if policy is not None else FlashPolicy()
    img = bytes(image)
    img_sha = _sha256_hex(img) if img else ""
    caps = provider_capabilities(provider)
    is_recovery = operation == "recovery"

    checks = _check_image_and_provider(
        provider,
        caps,
        img,
        img_sha=img_sha,
        eff_policy=eff_policy,
        operation=operation,
    )
    checks.extend(_check_policy_gates(provider, caps, eff_policy))

    ident, id_size_checks = _check_identity_and_size(
        provider,
        connection,
        caps,
        img,
        rom_definition=rom_definition,
        eff_policy=eff_policy,
        is_recovery=is_recovery,
        ecu_identity=ecu_identity,
    )
    checks.extend(id_size_checks)

    image_rom_id, advisory_supersession, rom_id_mismatch, rom_id_checks = (
        _check_rom_id_and_supersession(
            img,
            rom_definition,
            ident,
            caps=caps,
            eff_policy=eff_policy,
            is_recovery=is_recovery,
            supersessions=supersessions,
            write_mode=write_mode,
            resolution=resolution,
        )
    )
    checks.extend(rom_id_checks)

    requires_full_write, full_write_reason, write_constraints, constraint_checks = (
        evaluate_preflight_write_constraints(
            provider,
            img,
            caps=caps,
            is_recovery=is_recovery,
            rom_id_mismatch=rom_id_mismatch,
            rom_definition=rom_definition,
            resolution=resolution,
            reference_image=reference_image,
            advisory_supersession=advisory_supersession,
            write_mode=write_mode,
            existing_checks=checks,
        )
    )
    checks.extend(constraint_checks)

    checksum_report: ChecksumReport | None = None
    if eff_policy.require_checksum:
        if not img:
            checks.append(
                FlashPreflightCheck(
                    code="checksum_valid",
                    passed=False,
                    blocking=True,
                    detail="Cannot verify checksums on an empty image.",
                )
            )
        else:
            eff_prot_end = max(0, int(caps.protected_prefix_bytes))
            ok_cs, checksum_report, detail_cs = _verify_writable_image_checksums(
                img,
                rom_definition=rom_definition,
                checksum_verifier=checksum_verifier,
                checksum_registry=checksum_registry,
                provider=provider,
                prot_end=eff_prot_end,
            )
            checks.append(
                FlashPreflightCheck(
                    code="checksum_valid",
                    passed=ok_cs,
                    blocking=True,
                    detail=detail_cs,
                )
            )

    vbatt, vbatt_backup_checks = _check_battery_and_backup_dir(
        provider, connection, ident, eff_policy, is_recovery=is_recovery
    )
    checks.extend(vbatt_backup_checks)

    exp_token, confirm_check = _check_operator_confirmation(
        ident,
        image_rom_id,
        img_sha,
        operation=operation,
        eff_policy=eff_policy,
        confirmed=confirmed,
        confirm_token=confirm_token,
        advisory_supersession=advisory_supersession,
    )
    checks.append(confirm_check)

    passed = all(c.passed or not c.blocking for c in checks)
    return FlashPreflightReport(
        passed=passed,
        operation=operation,
        checks=tuple(checks),
        ecu_identity=ident,
        checksum_report=checksum_report,
        battery_voltage=vbatt,
        image_size=len(img),
        image_sha256=img_sha,
        image_rom_id=image_rom_id,
        expected_token=exp_token,
        supersession=advisory_supersession,
        rom_id_mismatch=rom_id_mismatch,
        requires_full_write=requires_full_write,
        full_write_reason=full_write_reason,
        write_constraints=write_constraints,
    )


__all__ = ["evaluate_preflight"]
