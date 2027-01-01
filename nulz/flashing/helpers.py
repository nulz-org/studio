"""Provider probing, call adapters, ROM ID matching, and checksum verification helpers."""

from __future__ import annotations

import contextlib
import inspect
import math
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal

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
from nulz.flashing.types import FlashEcuIdentity
from nulz.plugins.api import FlashResult
from nulz.rom.checksums import (
    ChecksumRegistry,
    ChecksumReport,
    default_checksum_registry,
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
    "audit_writable_image_checksums",
    "compare_rom_images",
    "format_advisory_supersession",
    "format_compare_summary",
    "format_unknown_cross_flash_warning",
    "provider_capabilities",
    "resolve_advisory_supersession",
    "write_atomic_backup",
]
