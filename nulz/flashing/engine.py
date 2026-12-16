"""Fail-closed flashing state machine, preflight gates, diffing, and atomic backups."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Any, Callable, Mapping

from tools.can_dashboard.flashing.types import (
    FlashAbortedError,
    FlashCapabilities,
    FlashCompareReport,
    FlashDiffRegion,
    FlashEcuIdentity,
    FlashOperation,
    FlashPolicy,
    FlashPreflightCheck,
    FlashPreflightReport,
    FlashProgress,
    FlashSessionOutcome,
    FlashState,
    FlashWriteMode,
    expected_confirmation_token,
    is_active_flash_state,
)
from tools.can_dashboard.plugins.api import FlashProvider, FlashResult
from tools.can_dashboard.rom.checksums import (
    ChecksumError,
    ChecksumRegistry,
    ChecksumReport,
    default_checksum_registry,
    verify_rom_definition_checksums,
)
from tools.can_dashboard.rom.defs import RomDefinition

_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MAX_DIFF_REGIONS = 256


def _sha256_hex(data: bytes | bytearray) -> str:
    return hashlib.sha256(data).hexdigest()


def provider_capabilities(provider: Any) -> FlashCapabilities:
    """Query optional ``provider.capabilities()`` with fail-closed defaults."""
    cap_fn = getattr(provider, "capabilities", None)
    if callable(cap_fn):
        caps = cap_fn()
        if isinstance(caps, FlashCapabilities):
            return caps
    return FlashCapabilities(
        supports_read=callable(getattr(provider, "read_rom", None)),
        supports_verify=callable(getattr(provider, "verify_rom", None)),
        supports_write=callable(getattr(provider, "write_rom", None)),
        supports_block_write=callable(getattr(provider, "write_blocks", None)),
        supports_recovery=callable(getattr(provider, "recover_ecu", None))
        or callable(getattr(provider, "write_rom", None)),
        write_hardware_qualified=False,
        read_only_default=True,
    )


def compare_rom_images(
    ecu_bytes: bytes | bytearray,
    image_bytes: bytes | bytearray,
    *,
    block_size: int = 0x10000,
) -> FlashCompareReport:
    """Compare ECU readback bytes against a candidate ROM image and erase blocks."""
    ecu = bytes(ecu_bytes)
    img = bytes(image_bytes)
    bsize = max(1, int(block_size))
    ecu_sha = _sha256_hex(ecu)
    img_sha = _sha256_hex(img)

    if len(ecu) == len(img) and ecu == img:
        return FlashCompareReport(
            ecu_sha256=ecu_sha,
            image_sha256=img_sha,
            ecu_size=len(ecu),
            image_size=len(img),
            identical=True,
            differing_bytes=0,
            diff_regions=(),
            differing_blocks=(),
            block_size=bsize,
        )

    common_len = min(len(ecu), len(img))
    max_len = max(len(ecu), len(img))
    diff_bytes = max_len - common_len
    regions: list[FlashDiffRegion] = []
    diff_blocks: set[int] = set()

    run_start: int | None = None
    for idx in range(common_len):
        if ecu[idx] != img[idx]:
            diff_bytes += 1
            diff_blocks.add(idx // bsize)
            if run_start is None:
                run_start = idx
        elif run_start is not None:
            if len(regions) < _MAX_DIFF_REGIONS:
                regions.append(
                    FlashDiffRegion(
                        offset=run_start,
                        length=idx - run_start,
                        block_index=run_start // bsize,
                    )
                )
            run_start = None
    if run_start is not None and len(regions) < _MAX_DIFF_REGIONS:
        regions.append(
            FlashDiffRegion(
                offset=run_start,
                length=common_len - run_start,
                block_index=run_start // bsize,
            )
        )
    if max_len > common_len:
        if len(regions) < _MAX_DIFF_REGIONS:
            regions.append(
                FlashDiffRegion(
                    offset=common_len,
                    length=max_len - common_len,
                    block_index=common_len // bsize,
                )
            )
        for offset in range(common_len, max_len, bsize):
            diff_blocks.add(offset // bsize)
        diff_blocks.add((max_len - 1) // bsize)

    return FlashCompareReport(
        ecu_sha256=ecu_sha,
        image_sha256=img_sha,
        ecu_size=len(ecu),
        image_size=len(img),
        identical=False,
        differing_bytes=diff_bytes,
        diff_regions=tuple(regions),
        differing_blocks=tuple(sorted(diff_blocks)),
        block_size=bsize,
    )


def _atomic_write_bytes(target: Path, payload: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=target.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def write_atomic_backup(
    rom_bytes: bytes | bytearray,
    backup_dir: Path | str,
    *,
    ecu_id: str = "",
    rom_id: str = "",
    provider_id: str = "",
    extra_meta: Mapping[str, Any] | None = None,
) -> tuple[Path, Path]:
    """Persist an ECU readback backup atomically and verify its SHA-256 on disk.

    Returns ``(bin_path, meta_path)``. Raises ``OSError`` or ``ValueError`` if the
    image is empty, cannot be persisted, or fails read-back verification.
    """
    payload = bytes(rom_bytes)
    if not payload:
        raise ValueError("cannot write empty ROM backup")
    root = Path(backup_dir)
    root.mkdir(parents=True, exist_ok=True)

    digest = _sha256_hex(payload)
    tag = _SAFE_FILENAME_RE.sub("_", (rom_id or ecu_id or "ecu").strip())[:32].strip("_") or "ecu"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base_name = f"{tag}_{stamp}_{digest[:8]}"
    bin_path = root / f"{base_name}.bin"
    counter = 1
    while bin_path.exists():
        bin_path = root / f"{base_name}_{counter}.bin"
        counter += 1
    meta_path = bin_path.with_suffix(".meta.json")

    _atomic_write_bytes(bin_path, payload)
    verified = bin_path.read_bytes()
    if len(verified) != len(payload) or _sha256_hex(verified) != digest:
        bin_path.unlink(missing_ok=True)
        raise OSError(f"backup verification failed for {bin_path}")

    meta_doc: dict[str, Any] = {
        "created_utc": stamp,
        "ecu_id": ecu_id,
        "rom_id": rom_id,
        "provider_id": provider_id,
        "size_bytes": len(payload),
        "sha256": digest,
        "file": bin_path.name,
    }
    if extra_meta:
        meta_doc["extra"] = dict(extra_meta)
    _atomic_write_bytes(
        meta_path,
        (json.dumps(meta_doc, indent=2, sort_keys=True) + "\n").encode("utf-8"),
    )
    return bin_path, meta_path


def _extract_embedded_rom_id(image: bytes, definition: RomDefinition) -> str:
    addr = definition.rom_id.internalidaddress
    expected = definition.rom_id.internalidstring
    if not expected or addr < 0 or addr + len(expected) > len(image):
        return ""
    raw = image[addr : addr + len(expected)]
    try:
        return raw.decode("ascii", errors="ignore").strip("\x00 ")
    except Exception:
        return ""


def _probe_ecu_identity(provider: Any, connection: Any) -> tuple[FlashEcuIdentity | None, str]:
    id_fn = getattr(provider, "identify_ecu", None)
    if callable(id_fn):
        try:
            ident = id_fn(connection)
            if isinstance(ident, FlashEcuIdentity):
                return ident, ""
        except Exception as exc:
            return None, str(exc)
    return None, ""


def _probe_battery_voltage(
    provider: Any,
    connection: Any,
    ecu_identity: FlashEcuIdentity | None,
) -> tuple[float | None, str]:
    if ecu_identity is not None and ecu_identity.battery_voltage is not None:
        v = float(ecu_identity.battery_voltage)
        if math.isfinite(v):
            return v, ""
    for obj in (provider, connection):
        fn = getattr(obj, "read_battery_voltage", None)
        if callable(fn):
            try:
                val = fn(connection) if obj is provider else fn()
            except TypeError:
                try:
                    val = fn()
                except Exception as exc:
                    return None, str(exc)
            except Exception as exc:
                return None, str(exc)
            if val is not None:
                v = float(val)
                if math.isfinite(v):
                    return v, ""
    return None, ""


def _normalize_id_token(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", (value or "").strip().upper())


def _ids_compatible(left: str, right: str) -> bool:
    a = _normalize_id_token(left)
    b = _normalize_id_token(right)
    if not a or not b:
        return True
    return a == b or a.endswith(b) or b.endswith(a)


class FlashStateMachine:
    """Fail-closed ECU flashing orchestrator independent of any UI toolkit.

    Enforces single-operation serialization, explicit operator confirmation tokens,
    mandatory preflight checks, atomic readback backups, dry-run simulation, abort
    handling, and post-write verification across all ``FlashProvider`` plugins.
    """

    def __init__(
        self,
        *,
        checksum_registry: ChecksumRegistry | None = None,
        on_state_change: Callable[[FlashState, bool], None] | None = None,
    ) -> None:
        self._checksum_registry = checksum_registry
        self._on_state_change = on_state_change
        self._op_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._state: FlashState = "idle"
        self._cancel_event = threading.Event()

    @property
    def state(self) -> FlashState:
        with self._state_lock:
            return self._state

    @property
    def is_active(self) -> bool:
        return is_active_flash_state(self.state)

    def abort(self) -> None:
        """Signal the active flashing operation to abort at the next safe checkpoint."""
        self._cancel_event.set()

    def _set_state(
        self,
        new_state: FlashState,
        *,
        on_progress: Callable[[FlashProgress], None] | None = None,
        bytes_done: int = 0,
        bytes_total: int = 0,
        block_index: int | None = None,
        block_total: int | None = None,
        message: str = "",
    ) -> None:
        with self._state_lock:
            self._state = new_state
        if self._on_state_change is not None:
            try:
                self._on_state_change(new_state, is_active_flash_state(new_state))
            except Exception:
                pass
        if on_progress is not None:
            on_progress(
                FlashProgress(
                    state=new_state,
                    bytes_done=bytes_done,
                    bytes_total=bytes_total,
                    block_index=block_index,
                    block_total=block_total,
                    message=message,
                )
            )

    def _check_cancelled(self) -> None:
        if self._cancel_event.is_set():
            raise FlashAbortedError("operation cancelled by operator")

    def preflight_write(
        self,
        provider: FlashProvider,
        connection: Any,
        image: bytes | bytearray,
        *,
        rom_definition: RomDefinition | None = None,
        policy: FlashPolicy | None = None,
        confirmed: bool = False,
        confirm_token: str = "",
        operation: FlashOperation = "write",
        checksum_verifier: Callable[[bytes], ChecksumReport | bool] | None = None,
        ecu_identity: FlashEcuIdentity | None = None,
    ) -> FlashPreflightReport:
        """Evaluate every fail-closed preflight safety gate without touching ECU flash."""
        eff_policy = policy if policy is not None else FlashPolicy()
        img = bytes(image)
        img_sha = _sha256_hex(img) if img else ""
        caps = provider_capabilities(provider)
        checks: list[FlashPreflightCheck] = []
        checksum_report: ChecksumReport | None = None
        is_recovery = operation == "recovery"
        real_write = not eff_policy.dry_run

        # 1. Image non-empty
        if img:
            checks.append(
                FlashPreflightCheck(
                    code="image_non_empty",
                    passed=True,
                    blocking=True,
                    detail=f"Image loaded ({len(img)} bytes, sha256={img_sha[:12]}).",
                )
            )
        else:
            checks.append(
                FlashPreflightCheck(
                    code="image_non_empty",
                    passed=False,
                    blocking=True,
                    detail="Target ROM image is empty.",
                )
            )

        # 2. Provider write / recovery support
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
        if real_write and (not caps.write_hardware_qualified) and (
            not eff_policy.allow_unqualified_write
        ):
            checks.append(
                FlashPreflightCheck(
                    code="hardware_qualification",
                    passed=False,
                    blocking=True,
                    detail=(
                        f"Provider {provider.provider_id!r} write path is not yet bench hardware "
                        f"qualified (fail-closed)."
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

        # 5. ECU identity probe
        ident = ecu_identity
        id_err = ""
        if ident is None:
            ident, id_err = _probe_ecu_identity(provider, connection)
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
            checks.append(
                FlashPreflightCheck(
                    code="ecu_identify",
                    passed=True,
                    blocking=True,
                    detail=f"ECU identified: {ident.display_id} ({ident.mcu or 'unknown MCU'}).",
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
                size_issues.append(
                    f"image size {len(img)} != ECU ROM size {ident.rom_size}"
                )
            if caps.expected_rom_sizes and len(img) not in caps.expected_rom_sizes:
                allowed = ", ".join(str(s) for s in caps.expected_rom_sizes)
                size_issues.append(
                    f"image size {len(img)} not in provider expected sizes ({allowed})"
                )
            if (
                rom_definition is not None
                and rom_definition.rom_id.filesize > 0
                and len(img) != rom_definition.rom_id.filesize
            ):
                size_issues.append(
                    f"image size {len(img)} != definition filesize {rom_definition.rom_id.filesize}"
                )
        if size_issues:
            checks.append(
                FlashPreflightCheck(
                    code="image_size_match",
                    passed=False,
                    blocking=True,
                    detail="; ".join(size_issues),
                )
            )
        else:
            checks.append(
                FlashPreflightCheck(
                    code="image_size_match",
                    passed=True,
                    blocking=True,
                    detail=f"Image size ({len(img)} bytes) matches target constraints.",
                )
            )

        # 7. ROM ID match
        image_rom_id = ""
        if rom_definition is not None:
            embedded = _extract_embedded_rom_id(img, rom_definition)
            image_rom_id = embedded or rom_definition.rom_id.xmlid
        ecu_rom_id = ident.rom_id or ident.ecu_id if ident is not None else ""
        if eff_policy.require_rom_id_match:
            if (
                rom_definition is not None
                and rom_definition.rom_id.internalidstring
                and img
            ):
                embedded = _extract_embedded_rom_id(img, rom_definition)
                if embedded and not _ids_compatible(embedded, rom_definition.rom_id.internalidstring):
                    checks.append(
                        FlashPreflightCheck(
                            code="rom_id_match",
                            passed=False,
                            blocking=True,
                            detail=(
                                f"Embedded image ID {embedded!r} does not match ROM definition "
                                f"{rom_definition.rom_id.internalidstring!r}."
                            ),
                        )
                    )
                elif ecu_rom_id and image_rom_id and not _ids_compatible(ecu_rom_id, image_rom_id):
                    checks.append(
                        FlashPreflightCheck(
                            code="rom_id_match",
                            passed=False,
                            blocking=True,
                            detail=(
                                f"ECU ROM ID {ecu_rom_id!r} does not match target image "
                                f"{image_rom_id!r}."
                            ),
                        )
                    )
                else:
                    checks.append(
                        FlashPreflightCheck(
                            code="rom_id_match",
                            passed=True,
                            blocking=True,
                            detail=(
                                f"ROM ID match verified ({ecu_rom_id or image_rom_id or 'unconstrained'})."
                            ),
                        )
                    )
            elif ecu_rom_id and image_rom_id and not _ids_compatible(ecu_rom_id, image_rom_id):
                checks.append(
                    FlashPreflightCheck(
                        code="rom_id_match",
                        passed=False,
                        blocking=True,
                        detail=f"ECU ROM ID {ecu_rom_id!r} does not match target image {image_rom_id!r}.",
                    )
                )
            else:
                checks.append(
                    FlashPreflightCheck(
                        code="rom_id_match",
                        passed=True,
                        blocking=True,
                        detail=f"ROM ID check passed ({ecu_rom_id or image_rom_id or 'no ECU ID constraint'}).",
                    )
                )

        # 8. Checksum verification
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
            elif checksum_verifier is not None:
                try:
                    vres = checksum_verifier(img)
                    if isinstance(vres, ChecksumReport):
                        checksum_report = vres
                        ok_cs = vres.valid
                        detail_cs = (
                            f"Checksums valid ({vres.layout_key}, {len(vres.domains)} domain(s))."
                            if ok_cs
                            else "Checksum mismatch: "
                            + ", ".join(
                                f"{d.key}={d.stored:#x}/{d.calculated:#x}"
                                for d in vres.mismatches
                            )
                        )
                    else:
                        ok_cs = bool(vres)
                        detail_cs = (
                            "Custom checksum verifier passed."
                            if ok_cs
                            else "Custom checksum verifier rejected the image."
                        )
                except Exception as exc:
                    ok_cs = False
                    detail_cs = f"Checksum verification error: {exc}"
                checks.append(
                    FlashPreflightCheck(
                        code="checksum_valid",
                        passed=ok_cs,
                        blocking=True,
                        detail=detail_cs,
                    )
                )
            elif rom_definition is not None:
                reg = self._checksum_registry or default_checksum_registry()
                try:
                    report = verify_rom_definition_checksums(img, rom_definition, registry=reg)
                except ChecksumError as exc:
                    checks.append(
                        FlashPreflightCheck(
                            code="checksum_valid",
                            passed=False,
                            blocking=True,
                            detail=f"Checksum verification failed: {exc}",
                        )
                    )
                else:
                    if report is None:
                        checks.append(
                            FlashPreflightCheck(
                                code="checksum_valid",
                                passed=False,
                                blocking=True,
                                detail=(
                                    f"No ChecksumProvider handles ROM definition "
                                    f"{rom_definition.rom_id.xmlid!r} (fail-closed)."
                                ),
                            )
                        )
                    else:
                        checksum_report = report
                        if report.valid:
                            checks.append(
                                FlashPreflightCheck(
                                    code="checksum_valid",
                                    passed=True,
                                    blocking=True,
                                    detail=(
                                        f"Checksums valid ({report.layout_key}, "
                                        f"{len(report.domains)} domain(s))."
                                    ),
                                )
                            )
                        else:
                            bad = ", ".join(
                                f"{d.key}={d.stored:#x}/{d.calculated:#x}"
                                for d in report.mismatches
                            )
                            checks.append(
                                FlashPreflightCheck(
                                    code="checksum_valid",
                                    passed=False,
                                    blocking=True,
                                    detail=f"Invalid ROM checksums: {bad}",
                                )
                            )
            else:
                checks.append(
                    FlashPreflightCheck(
                        code="checksum_valid",
                        passed=False,
                        blocking=True,
                        detail=(
                            "Checksum verification required, but neither RomDefinition nor "
                            "checksum_verifier was supplied (fail-closed)."
                        ),
                    )
                )

        # 9. Battery voltage check (blocking when readable & out of range; advisory when unavailable)
        vbatt, vbatt_err = _probe_battery_voltage(provider, connection, ident)
        if vbatt is not None:
            in_range = eff_policy.min_battery_voltage <= vbatt <= eff_policy.max_battery_voltage
            checks.append(
                FlashPreflightCheck(
                    code="battery_voltage",
                    passed=in_range,
                    blocking=True,
                    detail=(
                        f"Battery voltage {vbatt:.2f} V within "
                        f"[{eff_policy.min_battery_voltage:.1f}, {eff_policy.max_battery_voltage:.1f}] V."
                        if in_range
                        else (
                            f"Battery voltage {vbatt:.2f} V outside safe range "
                            f"[{eff_policy.min_battery_voltage:.1f}, {eff_policy.max_battery_voltage:.1f}] V."
                        )
                    ),
                )
            )
        else:
            checks.append(
                FlashPreflightCheck(
                    code="battery_voltage",
                    passed=False,
                    blocking=False,
                    detail=(
                        f"Battery voltage probe failed ({vbatt_err}); verify charger connected manually."
                        if vbatt_err
                        else "Adapter does not report battery voltage; verify stable >= 12.0 V supply."
                    ),
                )
            )

        # 10. Automatic readback backup directory check
        if (not is_recovery) and eff_policy.require_readback_backup and real_write:
            if eff_policy.backup_dir is None:
                checks.append(
                    FlashPreflightCheck(
                        code="backup_dir_ready",
                        passed=False,
                        blocking=True,
                        detail="Automatic readback backup is required, but backup_dir is not configured.",
                    )
                )
            else:
                try:
                    eff_policy.backup_dir.mkdir(parents=True, exist_ok=True)
                    checks.append(
                        FlashPreflightCheck(
                            code="backup_dir_ready",
                            passed=True,
                            blocking=True,
                            detail=f"Backup directory ready: {eff_policy.backup_dir}",
                        )
                    )
                except OSError as exc:
                    checks.append(
                        FlashPreflightCheck(
                            code="backup_dir_ready",
                            passed=False,
                            blocking=True,
                            detail=f"Backup directory is not writable: {exc}",
                        )
                    )

        # 11. Explicit operator confirmation & confirmation token
        token_ecu = ident.display_id if ident is not None else (image_rom_id or "ECU")
        exp_token = expected_confirmation_token(token_ecu, img_sha, operation=operation)
        if real_write:
            token_ok = bool(confirmed) and (confirm_token.strip().upper() == exp_token)
            checks.append(
                FlashPreflightCheck(
                    code="operator_confirmation",
                    passed=token_ok,
                    blocking=True,
                    detail=(
                        f"Explicit operator confirmation verified ({exp_token})."
                        if token_ok
                        else f"Explicit operator confirmation required: set confirmed=True and token {exp_token!r}."
                    ),
                )
            )
        else:
            checks.append(
                FlashPreflightCheck(
                    code="operator_confirmation",
                    passed=True,
                    blocking=True,
                    detail=f"Dry-run mode (live write would require token {exp_token!r}).",
                )
            )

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
        )

    def read_rom(
        self,
        provider: FlashProvider,
        connection: Any,
        *,
        output_path: Path | str | None = None,
        on_progress: Callable[[FlashProgress], None] | None = None,
    ) -> FlashSessionOutcome:
        """Read full ROM bytes from the ECU and optionally save atomically."""
        if not self._op_lock.acquire(blocking=False):
            return FlashSessionOutcome(
                ok=False,
                operation="read",
                state=self.state,
                error="another flashing operation is already in progress",
            )
        self._cancel_event.clear()
        try:
            caps = provider_capabilities(provider)
            if not caps.supports_read:
                self._set_state("error", on_progress=on_progress, message="Provider cannot read ROM.")
                return FlashSessionOutcome(
                    ok=False,
                    operation="read",
                    state="error",
                    error=f"provider {provider.provider_id!r} does not support ROM read",
                )
            self._set_state("preflight", on_progress=on_progress, message="Preparing ROM read...")
            self._check_cancelled()

            def _prog(done: int, total: int) -> None:
                self._check_cancelled()
                self._set_state(
                    "backup",
                    on_progress=on_progress,
                    bytes_done=done,
                    bytes_total=total,
                    message=f"Reading ECU ROM ({done}/{total} bytes)...",
                )

            data = bytes(provider.read_rom(connection, on_progress=_prog))
            self._check_cancelled()
            if not data:
                raise RuntimeError("ECU returned empty ROM image")
            digest = _sha256_hex(data)
            saved_path: Path | None = None
            if output_path is not None:
                saved_path = Path(output_path)
                _atomic_write_bytes(saved_path, data)
                if _sha256_hex(saved_path.read_bytes()) != digest:
                    raise OSError(f"saved ROM file failed SHA-256 verification: {saved_path}")
            self._set_state(
                "complete",
                on_progress=on_progress,
                bytes_done=len(data),
                bytes_total=len(data),
                message=f"ROM read complete ({len(data)} bytes, sha256={digest[:12]}).",
            )
            return FlashSessionOutcome(
                ok=True,
                operation="read",
                state="complete",
                bytes_transferred=len(data),
                sha256=digest,
                rom_bytes=data,
                backup_path=saved_path,
                detail=f"Read {len(data)} bytes (sha256={digest[:12]}).",
            )
        except FlashAbortedError as exc:
            self._set_state("aborted", on_progress=on_progress, message=str(exc))
            return FlashSessionOutcome(
                ok=False,
                operation="read",
                state="aborted",
                error=str(exc),
            )
        except Exception as exc:
            self._set_state("error", on_progress=on_progress, message=f"Read failed: {exc}")
            return FlashSessionOutcome(
                ok=False,
                operation="read",
                state="error",
                error=str(exc),
            )
        finally:
            self._op_lock.release()

    def verify_rom(
        self,
        provider: FlashProvider,
        connection: Any,
        image: bytes | bytearray,
        *,
        on_progress: Callable[[FlashProgress], None] | None = None,
    ) -> FlashSessionOutcome:
        """Verify ECU flash contents against ``image`` without modifying flash."""
        if not self._op_lock.acquire(blocking=False):
            return FlashSessionOutcome(
                ok=False,
                operation="verify",
                state=self.state,
                error="another flashing operation is already in progress",
            )
        self._cancel_event.clear()
        try:
            img = bytes(image)
            if not img:
                raise ValueError("cannot verify an empty image")
            self._set_state(
                "verifying",
                on_progress=on_progress,
                bytes_done=0,
                bytes_total=len(img),
                message="Verifying ECU flash against target image...",
            )
            self._check_cancelled()
            res: FlashResult = provider.verify_rom(connection, img)
            self._check_cancelled()
            digest = res.sha256 or _sha256_hex(img)
            if res.ok:
                self._set_state(
                    "complete",
                    on_progress=on_progress,
                    bytes_done=res.bytes_transferred or len(img),
                    bytes_total=len(img),
                    message=res.detail or "ECU flash matches target image.",
                )
                return FlashSessionOutcome(
                    ok=True,
                    operation="verify",
                    state="complete",
                    bytes_transferred=res.bytes_transferred or len(img),
                    sha256=digest,
                    detail=res.detail or "ECU flash verified identical to target image.",
                )
            self._set_state(
                "error",
                on_progress=on_progress,
                message=res.detail or "ECU flash verification mismatch.",
            )
            return FlashSessionOutcome(
                ok=False,
                operation="verify",
                state="error",
                bytes_transferred=res.bytes_transferred,
                sha256=digest,
                error=res.detail or "ECU flash does not match target image",
            )
        except FlashAbortedError as exc:
            self._set_state("aborted", on_progress=on_progress, message=str(exc))
            return FlashSessionOutcome(
                ok=False,
                operation="verify",
                state="aborted",
                error=str(exc),
            )
        except Exception as exc:
            self._set_state("error", on_progress=on_progress, message=f"Verify failed: {exc}")
            return FlashSessionOutcome(
                ok=False,
                operation="verify",
                state="error",
                error=str(exc),
            )
        finally:
            self._op_lock.release()

    def compare_rom(
        self,
        provider: FlashProvider,
        connection: Any,
        image: bytes | bytearray,
        *,
        block_size: int | None = None,
        on_progress: Callable[[FlashProgress], None] | None = None,
    ) -> FlashSessionOutcome:
        """Read ECU flash and compute byte/block diff against ``image``."""
        if not self._op_lock.acquire(blocking=False):
            return FlashSessionOutcome(
                ok=False,
                operation="compare",
                state=self.state,
                error="another flashing operation is already in progress",
            )
        self._cancel_event.clear()
        try:
            img = bytes(image)
            if not img:
                raise ValueError("cannot compare against an empty image")
            caps = provider_capabilities(provider)
            eff_block_size = int(block_size) if block_size is not None else caps.block_size
            self._set_state("preflight", on_progress=on_progress, message="Reading ECU for compare...")
            self._check_cancelled()

            def _prog(done: int, total: int) -> None:
                self._check_cancelled()
                self._set_state(
                    "verifying",
                    on_progress=on_progress,
                    bytes_done=done,
                    bytes_total=total,
                    message=f"Reading ECU for compare ({done}/{total} bytes)...",
                )

            ecu_bytes = bytes(provider.read_rom(connection, on_progress=_prog))
            self._check_cancelled()
            report = compare_rom_images(ecu_bytes, img, block_size=eff_block_size)
            summary = (
                "ECU flash and target image are byte-identical."
                if report.identical
                else (
                    f"{report.differing_bytes} byte(s) differ across "
                    f"{len(report.differing_blocks)} erase block(s): "
                    + ", ".join(str(b) for b in report.differing_blocks)
                )
            )
            self._set_state(
                "complete",
                on_progress=on_progress,
                bytes_done=len(ecu_bytes),
                bytes_total=len(ecu_bytes),
                message=summary,
            )
            return FlashSessionOutcome(
                ok=True,
                operation="compare",
                state="complete",
                bytes_transferred=len(ecu_bytes),
                sha256=report.ecu_sha256,
                rom_bytes=ecu_bytes,
                compare_report=report,
                detail=summary,
            )
        except FlashAbortedError as exc:
            self._set_state("aborted", on_progress=on_progress, message=str(exc))
            return FlashSessionOutcome(
                ok=False,
                operation="compare",
                state="aborted",
                error=str(exc),
            )
        except Exception as exc:
            self._set_state("error", on_progress=on_progress, message=f"Compare failed: {exc}")
            return FlashSessionOutcome(
                ok=False,
                operation="compare",
                state="error",
                error=str(exc),
            )
        finally:
            self._op_lock.release()

    def write_rom(
        self,
        provider: FlashProvider,
        connection: Any,
        image: bytes | bytearray,
        *,
        rom_definition: RomDefinition | None = None,
        policy: FlashPolicy | None = None,
        confirmed: bool = False,
        confirm_token: str = "",
        mode: FlashWriteMode = "block",
        checksum_verifier: Callable[[bytes], ChecksumReport | bool] | None = None,
        ecu_identity: FlashEcuIdentity | None = None,
        on_progress: Callable[[FlashProgress], None] | None = None,
    ) -> FlashSessionOutcome:
        """Execute a fail-closed ECU write (block or full) with mandatory preflight and backup."""
        if not self._op_lock.acquire(blocking=False):
            return FlashSessionOutcome(
                ok=False,
                operation="write",
                state=self.state,
                error="another flashing operation is already in progress",
            )
        self._cancel_event.clear()
        eff_policy = policy if policy is not None else FlashPolicy()
        img = bytes(image)
        img_sha = _sha256_hex(img) if img else ""
        caps = provider_capabilities(provider)
        backup_path: Path | None = None
        compare_report: FlashCompareReport | None = None
        preflight: FlashPreflightReport | None = None
        try:
            self._set_state("preflight", on_progress=on_progress, message="Running preflight gates...")
            self._check_cancelled()
            preflight = self.preflight_write(
                provider,
                connection,
                img,
                rom_definition=rom_definition,
                policy=eff_policy,
                confirmed=confirmed,
                confirm_token=confirm_token,
                operation="write",
                checksum_verifier=checksum_verifier,
                ecu_identity=ecu_identity,
            )
            if not preflight.passed:
                reasons = "; ".join(f"{c.code}: {c.detail}" for c in preflight.blocking_failures)
                self._set_state("error", on_progress=on_progress, message=f"Preflight blocked: {reasons}")
                return FlashSessionOutcome(
                    ok=False,
                    operation="write",
                    state="error",
                    dry_run=eff_policy.dry_run,
                    sha256=img_sha,
                    preflight=preflight,
                    error=f"preflight failed: {reasons}",
                )

            # Automatic stock/readback backup before ANY erase/write.
            ecu_readback: bytes | None = None
            need_readback = eff_policy.require_readback_backup or (mode == "block")
            if need_readback and caps.supports_read:
                self._set_state(
                    "backup",
                    on_progress=on_progress,
                    bytes_done=0,
                    bytes_total=len(img),
                    message="Reading current ECU ROM for automatic backup...",
                )
                self._check_cancelled()

                def _backup_prog(done: int, total: int) -> None:
                    self._check_cancelled()
                    self._set_state(
                        "backup",
                        on_progress=on_progress,
                        bytes_done=done,
                        bytes_total=total,
                        message=f"Backing up ECU ROM ({done}/{total} bytes)...",
                    )

                ecu_readback = bytes(provider.read_rom(connection, on_progress=_backup_prog))
                self._check_cancelled()
                if not ecu_readback:
                    raise RuntimeError("ECU readback backup returned empty data; aborting before erase")
                if eff_policy.require_readback_backup and eff_policy.backup_dir is not None:
                    ident = preflight.ecu_identity
                    backup_path, _meta_path = write_atomic_backup(
                        ecu_readback,
                        eff_policy.backup_dir,
                        ecu_id=ident.ecu_id if ident else "",
                        rom_id=ident.rom_id if ident else preflight.image_rom_id,
                        provider_id=provider.provider_id,
                    )
                compare_report = compare_rom_images(
                    ecu_readback, img, block_size=caps.block_size
                )
                if compare_report.identical:
                    self._set_state(
                        "complete",
                        on_progress=on_progress,
                        bytes_done=len(img),
                        bytes_total=len(img),
                        message="ECU flash already matches target image; no blocks erased or written.",
                    )
                    return FlashSessionOutcome(
                        ok=True,
                        operation="write",
                        state="complete",
                        dry_run=eff_policy.dry_run,
                        bytes_transferred=0,
                        sha256=img_sha,
                        backup_path=backup_path,
                        compare_report=compare_report,
                        preflight=preflight,
                        blocks_written=(),
                        detail="ECU flash is already identical to target image (0 blocks written).",
                    )
            elif eff_policy.require_readback_backup and not eff_policy.dry_run:
                raise RuntimeError(
                    "automatic readback backup required, but provider cannot read ECU ROM"
                )

            total_blocks = max(1, (len(img) + caps.block_size - 1) // caps.block_size)
            target_blocks = (
                compare_report.differing_blocks
                if (mode == "block" and compare_report is not None and compare_report.differing_blocks)
                else tuple(range(total_blocks))
            )

            self._check_cancelled()
            if eff_policy.dry_run:
                self._set_state(
                    "erasing",
                    on_progress=on_progress,
                    bytes_done=0,
                    bytes_total=len(img),
                    block_index=0,
                    block_total=len(target_blocks),
                    message=f"[DRY-RUN] Simulating erase of {len(target_blocks)} block(s)...",
                )
                for i, blk in enumerate(target_blocks):
                    self._check_cancelled()
                    b_start = blk * caps.block_size
                    b_end = min(len(img), b_start + caps.block_size)
                    self._set_state(
                        "writing",
                        on_progress=on_progress,
                        bytes_done=b_end,
                        bytes_total=len(img),
                        block_index=i + 1,
                        block_total=len(target_blocks),
                        message=f"[DRY-RUN] Simulating write block {blk} ({i + 1}/{len(target_blocks)})...",
                    )
                self._set_state(
                    "complete",
                    on_progress=on_progress,
                    bytes_done=len(img),
                    bytes_total=len(img),
                    block_index=len(target_blocks),
                    block_total=len(target_blocks),
                    message=f"[DRY-RUN] Simulation succeeded ({len(target_blocks)} block(s)); ECU not modified.",
                )
                return FlashSessionOutcome(
                    ok=True,
                    operation="write",
                    state="complete",
                    dry_run=True,
                    bytes_transferred=0,
                    sha256=img_sha,
                    backup_path=backup_path,
                    compare_report=compare_report,
                    preflight=preflight,
                    blocks_written=target_blocks,
                    detail=f"Dry-run simulation passed ({len(target_blocks)} block(s) planned).",
                )

            # Real ECU erase & write (preflight + backup passed).
            self._set_state(
                "erasing",
                on_progress=on_progress,
                bytes_done=0,
                bytes_total=len(img),
                block_index=0,
                block_total=len(target_blocks),
                message=f"Erasing and programming {len(target_blocks)} block(s)...",
            )

            def _write_prog(done: int, total: int) -> None:
                self._check_cancelled()
                self._set_state(
                    "writing",
                    on_progress=on_progress,
                    bytes_done=done,
                    bytes_total=total,
                    message=f"Programming ECU flash ({done}/{total} bytes)...",
                )

            write_blocks_fn = getattr(provider, "write_blocks", None)
            if mode == "block" and caps.supports_block_write and callable(write_blocks_fn):
                res: FlashResult = write_blocks_fn(
                    connection,
                    img,
                    target_blocks,
                    confirmed=True,
                    on_progress=_write_prog,
                )
            else:
                res = provider.write_rom(
                    connection,
                    img,
                    confirmed=True,
                    on_progress=_write_prog,
                )
            if not res.ok:
                self._set_state(
                    "error",
                    on_progress=on_progress,
                    message=res.detail or "ECU flash write failed.",
                )
                return FlashSessionOutcome(
                    ok=False,
                    operation="write",
                    state="error",
                    dry_run=False,
                    bytes_transferred=res.bytes_transferred,
                    sha256=res.sha256 or img_sha,
                    backup_path=backup_path,
                    compare_report=compare_report,
                    preflight=preflight,
                    blocks_written=target_blocks,
                    error=res.detail or "ECU flash write failed",
                )

            # Post-write verification
            if eff_policy.verify_after_write and caps.supports_verify:
                self._set_state(
                    "verifying",
                    on_progress=on_progress,
                    bytes_done=0,
                    bytes_total=len(img),
                    message="Verifying programmed ECU flash...",
                )
                vres = provider.verify_rom(connection, img)
                if not vres.ok:
                    self._set_state(
                        "error",
                        on_progress=on_progress,
                        message=f"Post-write verification failed: {vres.detail}",
                    )
                    return FlashSessionOutcome(
                        ok=False,
                        operation="write",
                        state="error",
                        dry_run=False,
                        bytes_transferred=res.bytes_transferred,
                        sha256=img_sha,
                        backup_path=backup_path,
                        compare_report=compare_report,
                        preflight=preflight,
                        blocks_written=target_blocks,
                        error=f"post-write verification failed: {vres.detail}",
                    )

            self._set_state(
                "complete",
                on_progress=on_progress,
                bytes_done=len(img),
                bytes_total=len(img),
                block_index=len(target_blocks),
                block_total=len(target_blocks),
                message=f"ECU write complete and verified ({len(target_blocks)} block(s)).",
            )
            return FlashSessionOutcome(
                ok=True,
                operation="write",
                state="complete",
                dry_run=False,
                bytes_transferred=res.bytes_transferred or len(img),
                sha256=img_sha,
                backup_path=backup_path,
                compare_report=compare_report,
                preflight=preflight,
                blocks_written=target_blocks,
                detail=res.detail or f"Programmed and verified {len(target_blocks)} block(s).",
            )
        except FlashAbortedError as exc:
            self._set_state("aborted", on_progress=on_progress, message=str(exc))
            return FlashSessionOutcome(
                ok=False,
                operation="write",
                state="aborted",
                dry_run=eff_policy.dry_run,
                sha256=img_sha,
                backup_path=backup_path,
                compare_report=compare_report,
                preflight=preflight,
                error=str(exc),
            )
        except Exception as exc:
            self._set_state("error", on_progress=on_progress, message=f"Write failed: {exc}")
            return FlashSessionOutcome(
                ok=False,
                operation="write",
                state="error",
                dry_run=eff_policy.dry_run,
                sha256=img_sha,
                backup_path=backup_path,
                compare_report=compare_report,
                preflight=preflight,
                error=str(exc),
            )
        finally:
            self._op_lock.release()

    def recover_ecu(
        self,
        provider: FlashProvider,
        connection: Any,
        backup_image: bytes | bytearray,
        *,
        rom_definition: RomDefinition | None = None,
        policy: FlashPolicy | None = None,
        confirmed: bool = False,
        confirm_token: str = "",
        checksum_verifier: Callable[[bytes], ChecksumReport | bool] | None = None,
        ecu_identity: FlashEcuIdentity | None = None,
        on_progress: Callable[[FlashProgress], None] | None = None,
    ) -> FlashSessionOutcome:
        """Recover an ECU from a verified backup image (skips readback of corrupted flash)."""
        if not self._op_lock.acquire(blocking=False):
            return FlashSessionOutcome(
                ok=False,
                operation="recovery",
                state=self.state,
                error="another flashing operation is already in progress",
            )
        self._cancel_event.clear()
        eff_policy = policy if policy is not None else FlashPolicy()
        img = bytes(backup_image)
        img_sha = _sha256_hex(img) if img else ""
        caps = provider_capabilities(provider)
        preflight: FlashPreflightReport | None = None
        try:
            self._set_state("preflight", on_progress=on_progress, message="Running recovery preflight...")
            self._check_cancelled()
            preflight = self.preflight_write(
                provider,
                connection,
                img,
                rom_definition=rom_definition,
                policy=eff_policy,
                confirmed=confirmed,
                confirm_token=confirm_token,
                operation="recovery",
                checksum_verifier=checksum_verifier,
                ecu_identity=ecu_identity,
            )
            if not preflight.passed:
                reasons = "; ".join(f"{c.code}: {c.detail}" for c in preflight.blocking_failures)
                self._set_state(
                    "error",
                    on_progress=on_progress,
                    message=f"Recovery preflight blocked: {reasons}",
                )
                return FlashSessionOutcome(
                    ok=False,
                    operation="recovery",
                    state="error",
                    dry_run=eff_policy.dry_run,
                    sha256=img_sha,
                    preflight=preflight,
                    error=f"recovery preflight failed: {reasons}",
                )

            total_blocks = max(1, (len(img) + caps.block_size - 1) // caps.block_size)
            all_blocks = tuple(range(total_blocks))
            self._check_cancelled()

            if eff_policy.dry_run:
                self._set_state(
                    "recovering",
                    on_progress=on_progress,
                    bytes_done=len(img),
                    bytes_total=len(img),
                    block_index=total_blocks,
                    block_total=total_blocks,
                    message=f"[DRY-RUN] Simulated full ECU recovery ({len(img)} bytes).",
                )
                self._set_state(
                    "complete",
                    on_progress=on_progress,
                    bytes_done=len(img),
                    bytes_total=len(img),
                    message="[DRY-RUN] Recovery simulation succeeded; ECU not modified.",
                )
                return FlashSessionOutcome(
                    ok=True,
                    operation="recovery",
                    state="complete",
                    dry_run=True,
                    bytes_transferred=0,
                    sha256=img_sha,
                    preflight=preflight,
                    blocks_written=all_blocks,
                    detail="Dry-run recovery simulation passed.",
                )

            self._set_state(
                "recovering",
                on_progress=on_progress,
                bytes_done=0,
                bytes_total=len(img),
                message="Restoring backup image to ECU...",
            )

            def _rec_prog(done: int, total: int) -> None:
                self._check_cancelled()
                self._set_state(
                    "recovering",
                    on_progress=on_progress,
                    bytes_done=done,
                    bytes_total=total,
                    message=f"Recovering ECU flash ({done}/{total} bytes)...",
                )

            recover_fn = getattr(provider, "recover_ecu", None)
            if callable(recover_fn):
                res: FlashResult = recover_fn(
                    connection,
                    img,
                    confirmed=True,
                    on_progress=_rec_prog,
                )
            else:
                res = provider.write_rom(
                    connection,
                    img,
                    confirmed=True,
                    on_progress=_rec_prog,
                )
            if not res.ok:
                self._set_state(
                    "error",
                    on_progress=on_progress,
                    message=res.detail or "ECU recovery write failed.",
                )
                return FlashSessionOutcome(
                    ok=False,
                    operation="recovery",
                    state="error",
                    dry_run=False,
                    bytes_transferred=res.bytes_transferred,
                    sha256=img_sha,
                    preflight=preflight,
                    blocks_written=all_blocks,
                    error=res.detail or "ECU recovery write failed",
                )

            if eff_policy.verify_after_write and caps.supports_verify:
                self._set_state(
                    "verifying",
                    on_progress=on_progress,
                    bytes_done=0,
                    bytes_total=len(img),
                    message="Verifying recovered ECU flash...",
                )
                vres = provider.verify_rom(connection, img)
                if not vres.ok:
                    self._set_state(
                        "error",
                        on_progress=on_progress,
                        message=f"Post-recovery verification failed: {vres.detail}",
                    )
                    return FlashSessionOutcome(
                        ok=False,
                        operation="recovery",
                        state="error",
                        dry_run=False,
                        bytes_transferred=res.bytes_transferred,
                        sha256=img_sha,
                        preflight=preflight,
                        blocks_written=all_blocks,
                        error=f"post-recovery verification failed: {vres.detail}",
                    )

            self._set_state(
                "complete",
                on_progress=on_progress,
                bytes_done=len(img),
                bytes_total=len(img),
                message="ECU recovery complete and verified.",
            )
            return FlashSessionOutcome(
                ok=True,
                operation="recovery",
                state="complete",
                dry_run=False,
                bytes_transferred=res.bytes_transferred or len(img),
                sha256=img_sha,
                preflight=preflight,
                blocks_written=all_blocks,
                detail=res.detail or "ECU recovered and verified from backup image.",
            )
        except FlashAbortedError as exc:
            self._set_state("aborted", on_progress=on_progress, message=str(exc))
            return FlashSessionOutcome(
                ok=False,
                operation="recovery",
                state="aborted",
                dry_run=eff_policy.dry_run,
                sha256=img_sha,
                preflight=preflight,
                error=str(exc),
            )
        except Exception as exc:
            self._set_state("error", on_progress=on_progress, message=f"Recovery failed: {exc}")
            return FlashSessionOutcome(
                ok=False,
                operation="recovery",
                state="error",
                dry_run=eff_policy.dry_run,
                sha256=img_sha,
                preflight=preflight,
                error=str(exc),
            )
        finally:
            self._op_lock.release()


__all__ = [
    "FlashStateMachine",
    "compare_rom_images",
    "provider_capabilities",
    "write_atomic_backup",
]
