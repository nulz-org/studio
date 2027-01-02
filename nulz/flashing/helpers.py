"""Provider probing, call adapters, ROM ID matching, and checksum verification helpers."""

from __future__ import annotations

import contextlib
import inspect
import math
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal

from nulz.flashing.constraints import (
    NON_STOCK_MATCH_KINDS,
    is_resolution_verified_for_definition,
)
from nulz.flashing.rom_ops import (
    _atomic_write_bytes,
    _block_index_for_offset,
    _check_backup_dir_writable,
    _compute_block_progress,
    _format_progress_size,
    _format_size,
    _sha256_hex,
    _total_blocks_for_image,
    _validate_erase_blocks,
    compare_rom_images,
    format_compare_summary,
    provider_capabilities,
    write_atomic_backup,
)
from nulz.flashing.supersession import (
    format_advisory_supersession,
    format_unknown_cross_flash_warning,
    resolve_advisory_supersession,
)
from nulz.flashing.types import FlashCapabilities, FlashEcuIdentity
from nulz.plugins.api import FlashResult
from nulz.rom.checksums import (
    ChecksumRegistry,
    ChecksumReport,
    default_checksum_registry,
    recalculate_checksums,
    recalculate_rom_definition_checksums,
    resolve_checksum_provider,
    verify_checksums,
    verify_rom_definition_checksums,
)
from nulz.rom.defs import (
    RomDefinition,
    parse_hex_bytes,
    rom_ids_compatible,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz_studio_sdk.rom_overlays import RomImageResolution


def _extract_embedded_rom_id(image: bytes, definition: RomDefinition) -> str:
    addr = definition.rom_id.internal_id_address
    # Follow RomDefinition.match_image priority: internal_id_hex first, then internal_id_string.
    if definition.rom_id.internal_id_hex:
        try:
            expected_bytes = parse_hex_bytes(
                definition.rom_id.internal_id_hex, strict_single_token=True
            )
        except ValueError:
            return ""
        expected_len = len(expected_bytes)
        if expected_len > 0 and addr >= 0 and addr + expected_len <= len(image):
            return image[addr : addr + expected_len].hex().upper()
        return ""
    if definition.rom_id.internal_id_string:
        try:
            expected_len = len(definition.rom_id.internal_id_string.encode("latin-1"))
        except UnicodeEncodeError:
            return ""
        if expected_len > 0 and addr >= 0 and addr + expected_len <= len(image):
            raw = image[addr : addr + expected_len]
            with contextlib.suppress(Exception):
                return raw.decode("latin-1").strip("\x00 ")
    return ""


def _probe_ecu_identity(
    provider: Any,  # noqa: ANN401
    connection: Any,  # noqa: ANN401
) -> tuple[FlashEcuIdentity | None, str]:
    id_fn = getattr(provider, "identify_ecu", None)
    if callable(id_fn):
        try:
            ident = id_fn(connection)
            if isinstance(ident, FlashEcuIdentity):
                return ident, ""
        except Exception as exc:  # noqa: BLE001
            return None, str(exc)
    return None, ""


def _read_provider_ecu_identity(provider: Any) -> FlashEcuIdentity | None:  # noqa: ANN401
    """Read cached ECU identity published by a provider without extra bus I/O."""
    raw = getattr(provider, "last_ecu_identity", None)
    return raw if isinstance(raw, FlashEcuIdentity) else None


def _poll_provider_ecu_identity(
    provider: Any,  # noqa: ANN401
    prior_id: FlashEcuIdentity | None,
    ident_box: list[FlashEcuIdentity | None],
    emitted_ident: list[FlashEcuIdentity | None],
) -> FlashEcuIdentity | None:
    """Capture updated provider identity and return it once per distinct value."""
    cur_id = _read_provider_ecu_identity(provider)
    if cur_id is None or cur_id is prior_id:
        return None
    ident_box[0] = cur_id
    if cur_id != emitted_ident[0]:
        emitted_ident[0] = cur_id
        return cur_id
    return None


def _resolve_final_ecu_identity(
    provider: Any,  # noqa: ANN401
    prior_id: FlashEcuIdentity | None,
    ident_box: list[FlashEcuIdentity | None],
) -> FlashEcuIdentity | None:
    """Return ECU identity captured during the current operation upon completion."""
    cur_id = _read_provider_ecu_identity(provider)
    if cur_id is not None and cur_id is not prior_id:
        return cur_id
    return ident_box[0]


def _resolve_error_ecu_identity(
    provider: Any,  # noqa: ANN401
    prior_id: FlashEcuIdentity | None,
    ident_box: list[FlashEcuIdentity | None],
) -> FlashEcuIdentity | None:
    """Return ECU identity captured during the current operation on error/abort."""
    if ident_box[0] is not None:
        return ident_box[0]
    cur_id = _read_provider_ecu_identity(provider)
    return cur_id if cur_id is not prior_id else None


def _parse_finite_voltage(value: Any) -> tuple[float | None, str]:  # noqa: ANN401
    if value is None:
        return None, ""
    if isinstance(value, bool):
        return None, f"invalid boolean battery voltage reading: {value!r}"
    try:
        v = float(value)
    except (TypeError, ValueError) as exc:
        return None, f"non-numeric battery voltage reading {value!r}: {exc}"
    if not math.isfinite(v):
        return None, f"non-finite battery voltage reading: {value!r}"
    return v, ""


def _callable_takes_positional_arg(fn: Callable[..., Any]) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return True
    return any(
        p.kind
        in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.VAR_POSITIONAL,
        )
        for p in sig.parameters.values()
    )


def _voltage_probe_candidates(
    provider: Any,  # noqa: ANN401
    connection: Any,  # noqa: ANN401
) -> list[Any]:
    candidates: list[Any] = []
    for obj in (
        provider,
        connection,
        getattr(connection, "connection", None),
        getattr(connection, "_connection", None),
    ):
        if obj is not None and all(obj is not c for c in candidates):
            candidates.append(obj)
    return candidates


def _probe_battery_voltage(
    provider: Any,  # noqa: ANN401
    connection: Any,  # noqa: ANN401
    ecu_identity: FlashEcuIdentity | None,
) -> tuple[float | None, str]:
    last_err = ""
    if ecu_identity is not None and ecu_identity.battery_voltage is not None:
        v, err = _parse_finite_voltage(ecu_identity.battery_voltage)
        if v is not None:
            return v, ""
        if err:
            last_err = err
    for obj in _voltage_probe_candidates(provider, connection):
        fn = getattr(obj, "read_battery_voltage", None)
        if not callable(fn):
            continue
        try:
            val = (
                fn(connection) if (obj is provider and _callable_takes_positional_arg(fn)) else fn()
            )
        except Exception as exc:  # noqa: BLE001
            last_err = str(exc)
            continue
        v, err = _parse_finite_voltage(val)
        if v is not None:
            return v, ""
        if err:
            last_err = err
    return None, last_err


def _probe_live_vbat(
    provider: Any,  # noqa: ANN401
    connection: Any,  # noqa: ANN401
    *,
    last_hw_probe: list[float],
    min_interval_s: float = 0.5,
) -> float | None:
    """Read live battery voltage without injecting bus traffic on CAN adapters."""
    for obj in (
        connection,
        getattr(connection, "connection", None),
        getattr(connection, "_connection", None),
    ):
        if obj is None:
            continue
        cfg = getattr(obj, "config", None)
        if getattr(obj, "supports_non_intrusive_vbatt", False) or getattr(
            cfg, "provider_id", ""
        ) in {"j2534", "sm2"}:
            fn = getattr(obj, "read_battery_voltage", None)
            if callable(fn):
                now = time.monotonic()
                if not last_hw_probe or (now - last_hw_probe[0]) >= min_interval_s:
                    last_hw_probe[:] = [now]
                    with contextlib.suppress(Exception):
                        v, _ = _parse_finite_voltage(fn())
                        if v is not None:
                            return v
                return None
            break
    raw_v = getattr(provider, "last_battery_voltage", None)
    if raw_v is not None:
        v, _ = _parse_finite_voltage(raw_v)
        if v is not None:
            return v
    return None


def _ids_compatible(
    left: str,
    right: str,
    *,
    part_prefixes: tuple[str, ...] = (),
) -> bool:
    return rom_ids_compatible(left, right, part_prefixes=part_prefixes)


@dataclass(frozen=True)
class RomDefinitionImageAudit:
    """Offline ROM definition vs image verification shared by preflight and FlashDialog."""

    def_matches_image: bool
    resolution_verified: bool
    image_rom_id: str
    blocker_detail: str = ""


def audit_rom_definition_image_match(
    image: bytes,
    rom_definition: RomDefinition,
    resolution: RomImageResolution | None = None,
) -> RomDefinitionImageAudit:
    """Verify that ``image`` matches ``rom_definition`` directly or via a verified resolution."""
    def_matches_image = bool(image and rom_definition.match_image(image))
    resolution_verified = bool(
        image and is_resolution_verified_for_definition(image, rom_definition, resolution)
    )
    embedded = _extract_embedded_rom_id(image, rom_definition) if image else ""
    image_rom_id = (embedded or rom_definition.rom_id.xmlid) if def_matches_image else embedded

    if not image or (not def_matches_image and not resolution_verified):
        expected_id = (
            rom_definition.rom_id.internal_id_string
            or rom_definition.rom_id.internal_id_hex
            or rom_definition.rom_id.xmlid
        )
        res_note = (
            " (no matching verified RomImageResolution supplied)"
            if image and rom_definition.match_kind in NON_STOCK_MATCH_KINDS
            else ""
        )
        return RomDefinitionImageAudit(
            def_matches_image=def_matches_image,
            resolution_verified=resolution_verified,
            image_rom_id=image_rom_id,
            blocker_detail=(
                "Target image does not match ROM definition "
                f"{rom_definition.rom_id.xmlid!r} "
                f"(expected embedded ID {expected_id!r}, found {image_rom_id!r})"
                f"{res_note}."
            ),
        )

    if not def_matches_image and not image_rom_id:
        return RomDefinitionImageAudit(
            def_matches_image=def_matches_image,
            resolution_verified=resolution_verified,
            image_rom_id=image_rom_id,
            blocker_detail=(
                f"Target {rom_definition.match_kind} image has no readable embedded "
                f"ROM ID for definition {rom_definition.rom_id.xmlid!r}."
            ),
        )

    return RomDefinitionImageAudit(
        def_matches_image=def_matches_image,
        resolution_verified=resolution_verified,
        image_rom_id=image_rom_id,
    )


@dataclass(frozen=True)
class ImageSizeAudit:
    """Unified ROM image size audit shared by preflight and FlashDialog."""

    ok: bool
    preflight_detail: str
    ui_detail: str


def audit_image_size(
    image_size: int,
    *,
    ecu_identity: FlashEcuIdentity | None = None,
    caps: FlashCapabilities | None = None,
    rom_definition: RomDefinition | None = None,
) -> ImageSizeAudit:
    """Validate ``image_size`` against ECU identity, provider capabilities, and ROM definition."""
    size_str = _format_size(image_size)
    preflight_issues: list[str] = []
    ui_issues: list[str] = []

    if (
        ecu_identity is not None
        and ecu_identity.rom_size > 0
        and image_size != ecu_identity.rom_size
    ):
        preflight_issues.append(f"image size {image_size} != ECU ROM size {ecu_identity.rom_size}")
        ui_issues.append(
            f"ROM size mismatch: image is {size_str}, "
            f"ECU requires {_format_size(ecu_identity.rom_size)}."
        )
    if caps is not None and caps.expected_rom_sizes and image_size not in caps.expected_rom_sizes:
        allowed = ", ".join(str(s) for s in caps.expected_rom_sizes)
        expected_str = " / ".join(_format_size(s) for s in caps.expected_rom_sizes)
        preflight_issues.append(
            f"image size {image_size} not in provider expected sizes ({allowed})"
        )
        ui_issues.append(f"ROM size {size_str} is not supported by this flasher ({expected_str}).")
    if (
        rom_definition is not None
        and rom_definition.rom_id.file_size > 0
        and image_size != rom_definition.rom_id.file_size
    ):
        def_size = rom_definition.rom_id.file_size
        def_label = f" {rom_definition.rom_id.xmlid!r}" if rom_definition.rom_id.xmlid else ""
        preflight_issues.append(f"image size {image_size} != definition file_size {def_size}")
        ui_issues.append(
            f"ROM size mismatch: image is {size_str}, "
            f"ROM definition{def_label} requires {_format_size(def_size)}."
        )

    if preflight_issues:
        return ImageSizeAudit(
            ok=False,
            preflight_detail="; ".join(preflight_issues),
            ui_detail=" ".join(ui_issues),
        )
    return ImageSizeAudit(
        ok=True,
        preflight_detail=f"Image size ({size_str}) matches target constraints.",
        ui_detail="",
    )


def _strip_protected_stock_prefix(
    definition: RomDefinition | None,
    prot_end: int,
) -> RomDefinition | None:
    """Drop ``build_stock_prefix`` when it lies strictly inside the flasher's protected prefix."""
    if definition is None or prot_end <= 0:
        return definition
    layout = definition.checksum_layout
    if layout is None or layout.build_stock_prefix is None:
        return definition
    if layout.build_stock_prefix.end <= prot_end:
        return replace(definition, checksum_layout=replace(layout, build_stock_prefix=None))
    return definition


def _as_flash_result(value: object, call_name: str) -> FlashResult:
    if isinstance(value, FlashResult):
        return value
    raise TypeError(f"{call_name} returned {type(value).__name__}, expected FlashResult")


def _call_verify_rom(
    provider: Any,  # noqa: ANN401
    connection: Any,  # noqa: ANN401
    image: bytes,
    on_progress: Callable[[int, int], None] | None = None,
) -> FlashResult:
    verify_fn = provider.verify_rom
    if on_progress is not None:
        try:
            sig = inspect.signature(verify_fn)
            params = sig.parameters
            accepts_kw = "on_progress" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
        except (TypeError, ValueError):
            accepts_kw = False
        if accepts_kw:
            return _as_flash_result(
                verify_fn(connection, image, on_progress=on_progress), "verify_rom"
            )
    return _as_flash_result(verify_fn(connection, image), "verify_rom")


def _eval_checksum_report(
    report: ChecksumReport,
    eff_prot: int,
    *,
    mismatch_prefix: str = "Invalid ROM checksums: ",
) -> tuple[bool, ChecksumReport, str]:
    writable_mismatches = [d for d in report.mismatches if d.field >= eff_prot]
    ignored_low = [d for d in report.mismatches if d.field < eff_prot]
    writable_total = sum(1 for d in report.domains if d.field >= eff_prot)
    if not report.domains:
        return (
            False,
            report,
            f"Checksum report ({report.layout_key}) verified 0 domains (fail-closed).",
        )
    if writable_total <= 0:
        return (
            False,
            report,
            f"Checksum report ({report.layout_key}) verified 0 writable domains (fail-closed).",
        )
    if writable_mismatches:
        bad = ", ".join(f"{d.key}={d.stored:#x}/{d.calculated:#x}" for d in writable_mismatches)
        return False, report, f"{mismatch_prefix}{bad}"
    if ignored_low:
        ign_str = ", ".join(f"{d.key}={d.stored:#x}/{d.calculated:#x}" for d in ignored_low)
        msg = (
            f"Checksums valid ({report.layout_key}, {writable_total} writable domain(s); "
            f"ignored immutable low-ROM < 0x{eff_prot:X}: {ign_str})."
        )
        return True, report, msg
    return (
        True,
        report,
        f"Checksums valid ({report.layout_key}, {len(report.domains)} domain(s)).",
    )


ChecksumAuditSource = Literal[
    "verifier",
    "definition",
    "provider_fallback",
    "missing",
    "error",
]


@dataclass(frozen=True)
class WritableChecksumAudit:
    """Unified fail-closed checksum audit result shared by preflight and FlashDialog."""

    ok: bool
    report: ChecksumReport | None
    detail: str
    source: ChecksumAuditSource


def _interpret_verifier_result(
    vres: object,
    eff_prot: int,
) -> WritableChecksumAudit:
    if isinstance(vres, ChecksumReport):
        ok, rep, detail = _eval_checksum_report(
            vres, eff_prot, mismatch_prefix="Checksum mismatch: "
        )
        return WritableChecksumAudit(ok=ok, report=rep, detail=detail, source="verifier")
    if isinstance(vres, bool):
        msg = (
            "Custom checksum verifier passed."
            if vres
            else "Custom checksum verifier rejected the image."
        )
        return WritableChecksumAudit(ok=vres, report=None, detail=msg, source="verifier")
    msg = (
        f"Custom checksum verifier returned unexpected type {type(vres).__name__} "
        "(expected ChecksumReport or bool; fail-closed)."
    )
    return WritableChecksumAudit(ok=False, report=None, detail=msg, source="error")


def _verify_definition_checksums(
    image: bytes,
    rom_definition: RomDefinition,
    checksum_registry: ChecksumRegistry | None,
    eff_prot: int,
) -> WritableChecksumAudit:
    reg = checksum_registry or default_checksum_registry()
    eff_def = _strip_protected_stock_prefix(rom_definition, eff_prot) or rom_definition
    try:
        report = verify_rom_definition_checksums(image, eff_def, registry=reg)
        if report is None and rom_definition.checksum_layout is not None:
            report = verify_checksums(image, rom_definition.checksum_layout)
    except Exception as exc:  # noqa: BLE001
        return WritableChecksumAudit(
            ok=False,
            report=None,
            detail=f"Checksum verification failed: {exc}",
            source="error",
        )
    if report is None:
        msg = (
            f"No ChecksumProvider handles ROM definition "
            f"{rom_definition.rom_id.xmlid!r} (fail-closed)."
        )
        return WritableChecksumAudit(ok=False, report=None, detail=msg, source="missing")
    ok, rep, detail = _eval_checksum_report(report, eff_prot)
    return WritableChecksumAudit(ok=ok, report=rep, detail=detail, source="definition")


def audit_writable_image_checksums(  # noqa: PLR0913
    image: bytes,
    *,
    rom_definition: RomDefinition | None,
    checksum_verifier: Callable[[bytes], ChecksumReport | bool] | None,
    checksum_registry: ChecksumRegistry | None,
    provider: Any,  # noqa: ANN401
    prot_end: int,
) -> WritableChecksumAudit:
    """Audit writable checksum domains (``field >= prot_end``) with strict fail-closed rules.

    When ``rom_definition`` is present, provider fallback verification is never used:
    definitions without a matching ``ChecksumProvider`` or explicit ``checksum_layout``
    fail closed with ``source="missing"``.
    """
    eff_prot = max(0, int(prot_end))

    if checksum_verifier is not None:
        try:
            vres: object = checksum_verifier(image)
        except Exception as exc:  # noqa: BLE001
            return WritableChecksumAudit(
                ok=False,
                report=None,
                detail=f"Checksum verification error: {exc}",
                source="error",
            )
        return _interpret_verifier_result(vres, eff_prot)

    if rom_definition is not None:
        return _verify_definition_checksums(image, rom_definition, checksum_registry, eff_prot)

    prov_cs_fn = getattr(provider, "verify_image_checksums", None)
    if callable(prov_cs_fn):
        try:
            maybe_rep = prov_cs_fn(image)
        except Exception as exc:  # noqa: BLE001
            return WritableChecksumAudit(
                ok=False,
                report=None,
                detail=f"Provider checksum verification failed: {exc}",
                source="error",
            )
        if isinstance(maybe_rep, ChecksumReport) and maybe_rep.domains:
            ok, rep, detail = _eval_checksum_report(maybe_rep, eff_prot)
            return WritableChecksumAudit(
                ok=ok, report=rep, detail=detail, source="provider_fallback"
            )

    msg = (
        "Checksum verification required, but neither RomDefinition nor "
        "checksum_verifier was supplied (fail-closed)."
    )
    return WritableChecksumAudit(ok=False, report=None, detail=msg, source="missing")


def _apply_recalc_with_provider_hook(
    image: bytes,
    recalc_fn: Callable[[bytes], bytes],
    prov_recalc: object,
) -> bytes:
    recalc = recalc_fn(image)
    if callable(prov_recalc):
        with contextlib.suppress(Exception):
            raw_up = prov_recalc(recalc)
            if isinstance(raw_up, (bytes, bytearray)):
                recalc = recalc_fn(bytes(raw_up))
    return bytes(recalc)


def recalculate_writable_image_checksums(
    image: bytes,
    *,
    rom_definition: RomDefinition | None,
    checksum_registry: ChecksumRegistry | None,
    provider: Any,  # noqa: ANN401
    prot_end: int,
) -> bytes | None:
    """Recalculate writable checksums while preserving any protected low-ROM prefix."""
    eff_prot = prot_end if 0 < prot_end <= len(image) else 0
    orig_prefix = image[:eff_prot] if eff_prot > 0 else b""
    prov_recalc = (
        getattr(provider, "recalculate_image_checksums", None) if provider is not None else None
    )
    eff_def = _strip_protected_stock_prefix(rom_definition, eff_prot)
    cs_provider = (
        resolve_checksum_provider(eff_def, registry=checksum_registry)
        if eff_def is not None
        else None
    )
    updated: bytes | None = None
    if cs_provider is not None and eff_def is not None:
        updated = _apply_recalc_with_provider_hook(
            image,
            lambda raw: recalculate_rom_definition_checksums(
                raw,
                eff_def,
                registry=checksum_registry,
            ),
            prov_recalc,
        )
    elif rom_definition is not None and rom_definition.checksum_layout is not None:
        raw_layout = rom_definition.checksum_layout
        updated = _apply_recalc_with_provider_hook(
            image,
            lambda raw: recalculate_checksums(
                raw,
                raw_layout,
                protected_prefix_end=eff_prot,
            ),
            prov_recalc,
        )
    elif rom_definition is None and callable(prov_recalc):
        raw_up = prov_recalc(image)
        if isinstance(raw_up, (bytes, bytearray)):
            updated = bytes(raw_up)
    if updated is None:
        return None
    if eff_prot > 0:
        return orig_prefix + updated[eff_prot:]
    return updated


def _verify_writable_image_checksums(  # noqa: PLR0913
    image: bytes,
    *,
    rom_definition: RomDefinition | None,
    checksum_verifier: Callable[[bytes], ChecksumReport | bool] | None,
    checksum_registry: ChecksumRegistry | None,
    provider: Any,  # noqa: ANN401
    prot_end: int,
) -> tuple[bool, ChecksumReport | None, str]:
    """Verify checksums on writable domains (``field >= prot_end``)."""
    audit = audit_writable_image_checksums(
        image,
        rom_definition=rom_definition,
        checksum_verifier=checksum_verifier,
        checksum_registry=checksum_registry,
        provider=provider,
        prot_end=prot_end,
    )
    return audit.ok, audit.report, audit.detail


__all__ = [
    "ChecksumAuditSource",
    "ImageSizeAudit",
    "RomDefinitionImageAudit",
    "WritableChecksumAudit",
    "_as_flash_result",
    "_atomic_write_bytes",
    "_block_index_for_offset",
    "_call_verify_rom",
    "_check_backup_dir_writable",
    "_compute_block_progress",
    "_extract_embedded_rom_id",
    "_format_progress_size",
    "_format_size",
    "_ids_compatible",
    "_parse_finite_voltage",
    "_probe_battery_voltage",
    "_probe_ecu_identity",
    "_probe_live_vbat",
    "_sha256_hex",
    "_strip_protected_stock_prefix",
    "_total_blocks_for_image",
    "_validate_erase_blocks",
    "_verify_writable_image_checksums",
    "audit_image_size",
    "audit_rom_definition_image_match",
    "audit_writable_image_checksums",
    "compare_rom_images",
    "format_advisory_supersession",
    "format_compare_summary",
    "format_unknown_cross_flash_warning",
    "provider_capabilities",
    "recalculate_writable_image_checksums",
    "resolve_advisory_supersession",
    "write_atomic_backup",
]
