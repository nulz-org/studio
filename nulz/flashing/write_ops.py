"""Execution stages for fail-closed ECU ROM write workflows."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from nulz.flashing.helpers import (
    _as_flash_result,
    _call_verify_rom,
    _call_write_rom,
    _compute_block_progress,
    _format_progress_size,
    _probe_live_vbat,
    _sha256_hex,
    _total_blocks_for_image,
    _validate_erase_blocks,
    _verify_writable_image_checksums,
    compare_rom_images,
    provider_capabilities,
    write_atomic_backup,
)
from nulz.flashing.rom_ops import _compute_writable_blocks
from nulz.flashing.supersession import evaluate_supersession_stage_b
from nulz.flashing.types import (
    FlashAbortedError,
    FlashCapabilities,
    FlashCompareReport,
    FlashEcuIdentity,
    FlashOperation,
    FlashPolicy,
    FlashPreflightReport,
    FlashProgress,
    FlashSessionOutcome,
    FlashState,
    FlashWriteMode,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from nulz.plugins.api import FlashProvider, FlashResult
    from nulz.rom.checksums import ChecksumRegistry, ChecksumReport
    from nulz.rom.defs import RomDefinition, RomSupersession


class _FlashMachineHost(Protocol):
    """Internal state-machine host contract consumed by write/recovery executors."""

    _checksum_registry: ChecksumRegistry | None

    def _set_state(  # noqa: PLR0913
        self,
        new_state: FlashState,
        *,
        on_progress: Callable[[FlashProgress], None] | None = None,
        bytes_done: int = 0,
        bytes_total: int = 0,
        block_index: int | None = None,
        block_total: int | None = None,
        message: str = "",
        battery_voltage: float | None = None,
    ) -> None: ...

    def _check_cancelled(self) -> None: ...

    def _preflight_write_unlocked(  # noqa: PLR0913
        self,
        provider: FlashProvider,
        connection: Any,  # noqa: ANN401
        image: bytes | bytearray,
        *,
        rom_definition: RomDefinition | None = None,
        policy: FlashPolicy | None = None,
        confirmed: bool = False,
        confirm_token: str = "",
        operation: FlashOperation = "write",
        checksum_verifier: Callable[[bytes], ChecksumReport | bool] | None = None,
        ecu_identity: FlashEcuIdentity | None = None,
        supersessions: Mapping[str, RomSupersession] | None = None,
        write_mode: FlashWriteMode = "block",
    ) -> FlashPreflightReport: ...


@dataclass
class _WriteContext:
    img: bytes = b""
    img_sha: str = ""
    effective_img: bytes = b""
    effective_sha: str = ""
    eff_policy: FlashPolicy = field(default_factory=FlashPolicy)
    caps: FlashCapabilities = field(default_factory=FlashCapabilities)
    preflight: FlashPreflightReport | None = None
    ecu_readback: bytes | None = None
    backup_path: Path | None = None
    compare_report: FlashCompareReport | None = None
    supersession_note: str = ""
    actual_blocks: tuple[int, ...] = ()
    use_block_write: bool = False
    past_ponr: bool = False


def _read_and_persist_backup(
    host: _FlashMachineHost,
    ctx: _WriteContext,
    provider: FlashProvider,
    connection: Any,  # noqa: ANN401
    on_progress: Callable[[FlashProgress], None] | None,
) -> None:
    eff_policy = ctx.eff_policy
    caps = ctx.caps
    img = ctx.img
    host._set_state(  # noqa: SLF001
        "backup",
        on_progress=on_progress,
        bytes_done=0,
        bytes_total=len(img),
        message=(
            "Reading ECU ROM for dry-run diff..."
            if eff_policy.dry_run
            else "Reading current ECU ROM for automatic backup..."
        ),
    )
    host._check_cancelled()  # noqa: SLF001

    backup_vbat_ts: list[float] = []

    def _backup_prog(done: int, total: int) -> None:
        host._check_cancelled()  # noqa: SLF001
        blk_idx, blk_total = _compute_block_progress(done, total, None, caps)
        prefix = "Reading ECU ROM" if eff_policy.dry_run else "Backing up ECU ROM"
        host._set_state(  # noqa: SLF001
            "backup",
            on_progress=on_progress,
            bytes_done=done,
            bytes_total=total,
            block_index=blk_idx,
            block_total=blk_total,
            message=f"{prefix} ({_format_progress_size(done)} / {_format_progress_size(total)})...",
            battery_voltage=_probe_live_vbat(provider, connection, last_hw_probe=backup_vbat_ts),
        )

    ecu_readback = bytes(provider.read_rom(connection, on_progress=_backup_prog))
    host._check_cancelled()  # noqa: SLF001
    if not ecu_readback:
        raise RuntimeError("ECU readback backup returned empty data; aborting before erase")
    if eff_policy.require_size_match and len(ecu_readback) != len(img):
        raise RuntimeError(
            f"ECU readback size {len(ecu_readback)} != target image size {len(img)}; "
            "aborting before erase"
        )
    ctx.ecu_readback = ecu_readback
    # Persist backup atomically only for live writes (dry-run stays side-effect-free on disk).
    if (
        (not eff_policy.dry_run)
        and eff_policy.require_readback_backup
        and eff_policy.backup_dir is not None
        and ctx.preflight is not None
    ):
        ident = ctx.preflight.ecu_identity
        ctx.backup_path, _meta_path = write_atomic_backup(
            ecu_readback,
            eff_policy.backup_dir,
            ecu_id=ident.ecu_id if ident else "",
            rom_id=ident.rom_id if ident else ctx.preflight.image_rom_id,
            provider_id=provider.provider_id,
        )


def _perform_readback_and_backup(  # noqa: PLR0913
    host: _FlashMachineHost,
    ctx: _WriteContext,
    provider: FlashProvider,
    connection: Any,  # noqa: ANN401
    *,
    mode: FlashWriteMode,
    reference_image: bytes | bytearray | None,
    on_progress: Callable[[FlashProgress], None] | None,
) -> bool:
    """Populate ``ctx.ecu_readback``, ``ctx.backup_path``, and ``ctx.compare_report``."""
    eff_policy = ctx.eff_policy
    caps = ctx.caps
    img = ctx.img
    has_supplied_ref = (
        reference_image is not None
        and len(reference_image) == len(img)
        and not eff_policy.require_readback_backup
    )
    need_readback = (not eff_policy.dry_run and eff_policy.require_readback_backup) or (
        mode == "block" and not has_supplied_ref
    )
    if reference_image is not None and has_supplied_ref and mode == "block" and not need_readback:
        readback = bytes(reference_image)
        ctx.ecu_readback = readback
        prime_fn = getattr(provider, "prime_reference", None)
        if callable(prime_fn):
            prime_fn(connection, readback)
        ctx.compare_report = compare_rom_images(
            readback,
            img,
            block_size=caps.block_size,
            erase_blocks=caps.erase_blocks,
        )
        return True

    if need_readback and caps.supports_read:
        _read_and_persist_backup(host, ctx, provider, connection, on_progress)
    elif eff_policy.require_readback_backup and not eff_policy.dry_run:
        raise RuntimeError("automatic readback backup required, but provider cannot read ECU ROM")
    return has_supplied_ref


def _supersession_abort_outcome(
    host: _FlashMachineHost,
    ctx: _WriteContext,
    err_msg: str,
    on_progress: Callable[[FlashProgress], None] | None,
) -> FlashSessionOutcome:
    host._set_state("error", on_progress=on_progress, message=err_msg)  # noqa: SLF001
    return FlashSessionOutcome(
        ok=False,
        operation="write",
        state="error",
        dry_run=False,
        sha256=ctx.effective_sha,
        backup_path=ctx.backup_path,
        preflight=ctx.preflight,
        blocks_written=(),
        ecu_corrupted_possible=False,
        error=err_msg,
    )


def _apply_supersession_stage_b(  # noqa: PLR0913
    host: _FlashMachineHost,
    ctx: _WriteContext,
    provider: FlashProvider,
    *,
    rom_definition: RomDefinition | None,
    checksum_verifier: Callable[[bytes], ChecksumReport | bool] | None,
    on_progress: Callable[[FlashProgress], None] | None,
) -> FlashSessionOutcome | None:
    """Enforce Stage B bootloader SHA-256 verification and in-memory prefix splice."""
    preflight = ctx.preflight
    active_sup = preflight.supersession if preflight is not None else None
    if active_sup is None or ctx.eff_policy.dry_run:
        return None

    def _verify_spliced(spliced: bytes, splice_off: int) -> tuple[bool, str]:
        cs_ok, _cs_rep, cs_detail = _verify_writable_image_checksums(
            spliced,
            rom_definition=rom_definition,
            checksum_verifier=checksum_verifier,
            checksum_registry=host._checksum_registry,  # noqa: SLF001
            provider=provider,
            prot_end=max(int(ctx.caps.protected_prefix_bytes), splice_off),
            ignore_stock_prefix=True,
        )
        return cs_ok, cs_detail

    effective_img, effective_sha, note, err_msg = evaluate_supersession_stage_b(
        active_sup,
        ctx.img,
        ctx.img_sha,
        ctx.ecu_readback,
        require_checksum=ctx.eff_policy.require_checksum,
        verify_checksum_fn=_verify_spliced,
    )
    ctx.effective_img = effective_img
    ctx.effective_sha = effective_sha
    ctx.supersession_note = note
    if err_msg is not None:
        return _supersession_abort_outcome(host, ctx, err_msg, on_progress)
    return None


def _plan_target_blocks(
    ctx: _WriteContext,
    provider: FlashProvider,
    mode: FlashWriteMode,
) -> tuple[bool, tuple[int, ...]]:
    caps = ctx.caps
    total_blocks = _total_blocks_for_image(
        len(ctx.effective_img), block_size=caps.block_size, erase_blocks=caps.erase_blocks
    )
    active_sup = ctx.preflight.supersession if ctx.preflight is not None else None
    force_full_write = bool(active_sup is not None and active_sup.requires_full_write)
    write_blocks_fn = getattr(provider, "write_blocks", None)
    use_block_write = (
        (not force_full_write)
        and mode == "block"
        and caps.supports_block_write
        and callable(write_blocks_fn)
    )
    if not use_block_write:
        return False, tuple(range(total_blocks))

    if ctx.compare_report is not None and ctx.compare_report.differing_blocks:
        if ctx.ecu_readback is not None and len(ctx.ecu_readback) != len(ctx.effective_img):
            raise RuntimeError(
                f"cannot perform block write when ECU readback size ({len(ctx.ecu_readback)}) "
                f"differs from target image size ({len(ctx.effective_img)}); "
                "use full write or matching image"
            )
        if any(not (0 <= b < total_blocks) for b in ctx.compare_report.differing_blocks):
            raise RuntimeError(
                f"block diff contains out-of-range block index "
                f"{ctx.compare_report.differing_blocks!r} for total_blocks={total_blocks}; "
                "aborting before erase"
            )
        return True, tuple(ctx.compare_report.differing_blocks)

    has_protected_prefix = int(caps.protected_prefix_bytes or 0) > 0
    target_blocks = _compute_writable_blocks(
        caps, len(ctx.effective_img), total_blocks, cal_only=has_protected_prefix
    )
    return True, (target_blocks or tuple(range(total_blocks)))


def _run_dry_run_write(
    host: _FlashMachineHost,
    ctx: _WriteContext,
    on_progress: Callable[[FlashProgress], None] | None,
) -> FlashSessionOutcome:
    caps = ctx.caps
    img_len = len(ctx.effective_img)
    actual_blocks = ctx.actual_blocks
    host._set_state(  # noqa: SLF001
        "erasing",
        on_progress=on_progress,
        bytes_done=0,
        bytes_total=img_len,
        block_index=0,
        block_total=len(actual_blocks),
        message=f"[DRY-RUN] Simulating erase of {len(actual_blocks)} block(s)...",
    )
    for i, blk in enumerate(actual_blocks):
        host._check_cancelled()  # noqa: SLF001
        if caps.erase_blocks and 0 <= blk < len(caps.erase_blocks):
            b_end = min(img_len, caps.erase_blocks[blk][1])
        else:
            b_end = min(img_len, (blk + 1) * caps.block_size)
        host._set_state(  # noqa: SLF001
            "writing",
            on_progress=on_progress,
            bytes_done=b_end,
            bytes_total=img_len,
            block_index=i + 1,
            block_total=len(actual_blocks),
            message=f"[DRY-RUN] Simulating write block {blk} ({i + 1}/{len(actual_blocks)})...",
        )
    host._set_state(  # noqa: SLF001
        "complete",
        on_progress=on_progress,
        bytes_done=img_len,
        bytes_total=img_len,
        block_index=len(actual_blocks),
        block_total=len(actual_blocks),
        message=(
            f"[DRY-RUN] Simulation succeeded ({len(actual_blocks)} block(s)); ECU not modified."
        ),
    )
    return FlashSessionOutcome(
        ok=True,
        operation="write",
        state="complete",
        dry_run=True,
        bytes_transferred=0,
        sha256=ctx.effective_sha,
        backup_path=ctx.backup_path,
        compare_report=ctx.compare_report,
        preflight=ctx.preflight,
        blocks_written=actual_blocks,
        detail=f"Dry-run simulation passed ({len(actual_blocks)} block(s) planned).",
    )


def _run_post_flash_verify(  # noqa: PLR0913
    host: _FlashMachineHost,
    provider: FlashProvider,
    connection: Any,  # noqa: ANN401
    image: bytes,
    *,
    caps: FlashCapabilities,
    vbat_probe_ts: list[float],
    label: str,
    on_progress: Callable[[FlashProgress], None] | None,
) -> FlashResult:
    if not caps.supports_verify:
        raise RuntimeError(
            f"post-{label} verification required, but provider {provider.provider_id!r} "
            "cannot verify"
        )
    verb = "programmed" if label == "write" else "recovered"
    host._set_state(  # noqa: SLF001
        "verifying",
        on_progress=on_progress,
        bytes_done=0,
        bytes_total=len(image),
        message=f"Verifying {verb} ECU flash...",
    )

    def _ver_prog(done: int, total: int) -> None:
        blk_idx, blk_total = _compute_block_progress(done, total, None, caps)
        host._set_state(  # noqa: SLF001
            "verifying",
            on_progress=on_progress,
            bytes_done=done,
            bytes_total=total,
            block_index=blk_idx,
            block_total=blk_total,
            message=(
                f"Verifying {verb} ECU flash "
                f"({_format_progress_size(done)} / {_format_progress_size(total)})..."
            ),
            battery_voltage=_probe_live_vbat(provider, connection, last_hw_probe=vbat_probe_ts),
        )

    return _call_verify_rom(provider, connection, image, _ver_prog)


def _execute_live_write(
    host: _FlashMachineHost,
    ctx: _WriteContext,
    provider: FlashProvider,
    connection: Any,  # noqa: ANN401
    on_progress: Callable[[FlashProgress], None] | None,
) -> FlashSessionOutcome:
    caps = ctx.caps
    actual_blocks = ctx.actual_blocks
    effective_img = ctx.effective_img
    active_sup = ctx.preflight.supersession if ctx.preflight is not None else None

    ctx.past_ponr = True
    host._set_state(  # noqa: SLF001
        "erasing",
        on_progress=on_progress,
        bytes_done=0,
        bytes_total=len(effective_img),
        block_index=0,
        block_total=len(actual_blocks),
        message=f"Erasing and programming {len(actual_blocks)} block(s) (do not interrupt)...",
    )

    vbat_probe_ts: list[float] = []

    def _write_prog(done: int, total: int) -> None:
        blk_idx, blk_total = _compute_block_progress(done, total, actual_blocks, caps)
        host._set_state(  # noqa: SLF001
            "writing",
            on_progress=on_progress,
            bytes_done=done,
            bytes_total=total,
            block_index=blk_idx,
            block_total=blk_total,
            message=(
                f"Programming ECU flash "
                f"({_format_progress_size(done)} / {_format_progress_size(total)})..."
            ),
            battery_voltage=_probe_live_vbat(provider, connection, last_hw_probe=vbat_probe_ts),
        )

    if ctx.use_block_write:
        write_blocks_fn = getattr(provider, "write_blocks", None)
        if not callable(write_blocks_fn):
            raise RuntimeError(f"provider {provider.provider_id!r} missing write_blocks")
        res = _as_flash_result(
            write_blocks_fn(
                connection,
                effective_img,
                actual_blocks,
                confirmed=True,
                on_progress=_write_prog,
            ),
            "write_blocks",
        )
    else:
        res = _call_write_rom(
            provider,
            connection,
            effective_img,
            confirmed=True,
            on_progress=_write_prog,
            reference_image=ctx.ecu_readback if active_sup is not None else None,
        )

    if not res.ok:
        corrupted = res.ecu_modified is not False
        host._set_state(  # noqa: SLF001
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
            sha256=res.sha256 or ctx.effective_sha,
            backup_path=ctx.backup_path,
            compare_report=ctx.compare_report,
            preflight=ctx.preflight,
            blocks_written=actual_blocks if corrupted else (),
            ecu_corrupted_possible=corrupted,
            error=res.detail or "ECU flash write failed",
        )

    verified = False
    if ctx.eff_policy.verify_after_write:
        vres = _run_post_flash_verify(
            host,
            provider,
            connection,
            effective_img,
            caps=caps,
            vbat_probe_ts=vbat_probe_ts,
            label="write",
            on_progress=on_progress,
        )
        if not vres.ok:
            host._set_state(  # noqa: SLF001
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
                sha256=ctx.effective_sha,
                backup_path=ctx.backup_path,
                compare_report=ctx.compare_report,
                preflight=ctx.preflight,
                blocks_written=actual_blocks,
                ecu_corrupted_possible=True,
                error=f"post-write verification failed: {vres.detail}",
            )
        verified = True

    complete_msg = (
        f"ECU write complete and verified ({len(actual_blocks)} block(s))."
        if verified
        else (
            res.detail
            if caps.self_verifying_write and res.detail
            else f"ECU write complete ({len(actual_blocks)} block(s))."
        )
    )
    detail_msg = res.detail or complete_msg
    if ctx.supersession_note:
        detail_msg = f"{detail_msg} {ctx.supersession_note}"
    host._set_state(  # noqa: SLF001
        "complete",
        on_progress=on_progress,
        bytes_done=len(effective_img),
        bytes_total=len(effective_img),
        block_index=len(actual_blocks),
        block_total=len(actual_blocks),
        message=complete_msg,
        battery_voltage=_probe_live_vbat(provider, connection, last_hw_probe=[]),
    )
    return FlashSessionOutcome(
        ok=True,
        operation="write",
        state="complete",
        dry_run=False,
        bytes_transferred=res.bytes_transferred or len(effective_img),
        sha256=ctx.effective_sha,
        rom_bytes=effective_img if active_sup is not None else None,
        backup_path=ctx.backup_path,
        compare_report=ctx.compare_report,
        preflight=ctx.preflight,
        blocks_written=actual_blocks,
        detail=detail_msg,
    )


def _run_write_pipeline(  # noqa: PLR0913
    host: _FlashMachineHost,
    ctx: _WriteContext,
    provider: FlashProvider,
    connection: Any,  # noqa: ANN401
    *,
    rom_definition: RomDefinition | None,
    confirmed: bool,
    confirm_token: str,
    mode: FlashWriteMode,
    checksum_verifier: Callable[[bytes], ChecksumReport | bool] | None,
    ecu_identity: FlashEcuIdentity | None,
    reference_image: bytes | bytearray | None,
    supersessions: Mapping[str, RomSupersession] | None,
    on_progress: Callable[[FlashProgress], None] | None,
) -> FlashSessionOutcome:
    eff_policy = ctx.eff_policy
    caps = ctx.caps
    if mode not in ("block", "full"):
        raise ValueError(f"invalid flash write mode {mode!r}; expected 'block' or 'full'")
    host._set_state("preflight", on_progress=on_progress, message="Running preflight gates...")  # noqa: SLF001
    host._check_cancelled()  # noqa: SLF001
    # On live writes never trust a stale caller-supplied ECU identity or battery voltage.
    live_ident = ecu_identity if eff_policy.dry_run else None
    ctx.preflight = host._preflight_write_unlocked(  # noqa: SLF001
        provider,
        connection,
        ctx.img,
        rom_definition=rom_definition,
        policy=eff_policy,
        confirmed=confirmed,
        confirm_token=confirm_token,
        operation="write",
        checksum_verifier=checksum_verifier,
        ecu_identity=live_ident,
        supersessions=supersessions,
        write_mode=mode,
    )
    if not ctx.preflight.passed:
        reasons = "; ".join(f"{c.code}: {c.detail}" for c in ctx.preflight.blocking_failures)
        host._set_state(  # noqa: SLF001
            "error", on_progress=on_progress, message=f"Preflight blocked: {reasons}"
        )
        return FlashSessionOutcome(
            ok=False,
            operation="write",
            state="error",
            dry_run=eff_policy.dry_run,
            sha256=ctx.img_sha,
            preflight=ctx.preflight,
            error=f"preflight failed: {reasons}",
        )

    if caps.erase_blocks:
        _validate_erase_blocks(
            caps.erase_blocks, expected_size=len(ctx.img), require_contiguous=True
        )
    elif caps.block_size <= 0:
        raise ValueError(f"invalid provider block_size={caps.block_size}")

    has_supplied_ref = _perform_readback_and_backup(
        host,
        ctx,
        provider,
        connection,
        mode=mode,
        reference_image=reference_image,
        on_progress=on_progress,
    )

    sup_abort = _apply_supersession_stage_b(
        host,
        ctx,
        provider,
        rom_definition=rom_definition,
        checksum_verifier=checksum_verifier,
        on_progress=on_progress,
    )
    if sup_abort is not None:
        return sup_abort

    if ctx.ecu_readback is not None and (
        ctx.compare_report is None or ctx.effective_img is not ctx.img
    ):
        ctx.compare_report = compare_rom_images(
            ctx.ecu_readback,
            ctx.effective_img,
            block_size=caps.block_size,
            erase_blocks=caps.erase_blocks,
        )

    if ctx.compare_report is not None and ctx.compare_report.identical and not has_supplied_ref:
        host._set_state(  # noqa: SLF001
            "complete",
            on_progress=on_progress,
            bytes_done=len(ctx.effective_img),
            bytes_total=len(ctx.effective_img),
            message="ECU flash already matches target image; no blocks erased or written.",
        )
        return FlashSessionOutcome(
            ok=True,
            operation="write",
            state="complete",
            dry_run=eff_policy.dry_run,
            bytes_transferred=0,
            sha256=ctx.effective_sha,
            backup_path=ctx.backup_path,
            compare_report=ctx.compare_report,
            preflight=ctx.preflight,
            blocks_written=(),
            detail="ECU flash is already identical to target image (0 blocks written).",
        )

    ctx.use_block_write, ctx.actual_blocks = _plan_target_blocks(ctx, provider, mode)
    host._check_cancelled()  # noqa: SLF001
    if eff_policy.dry_run:
        return _run_dry_run_write(host, ctx, on_progress)
    return _execute_live_write(host, ctx, provider, connection, on_progress)


def execute_write_rom(  # noqa: PLR0913
    host: _FlashMachineHost,
    provider: FlashProvider,
    connection: Any,  # noqa: ANN401
    image: bytes | bytearray,
    *,
    rom_definition: RomDefinition | None = None,
    policy: FlashPolicy | None = None,
    confirmed: bool = False,
    confirm_token: str = "",
    mode: FlashWriteMode = "block",
    checksum_verifier: Callable[[bytes], ChecksumReport | bool] | None = None,
    ecu_identity: FlashEcuIdentity | None = None,
    reference_image: bytes | bytearray | None = None,
    supersessions: Mapping[str, RomSupersession] | None = None,
    on_progress: Callable[[FlashProgress], None] | None = None,
) -> FlashSessionOutcome:
    """Run the full fail-closed write pipeline inside an already-locked state machine."""
    eff_policy = policy if policy is not None else FlashPolicy()
    ctx = _WriteContext(eff_policy=eff_policy)
    try:
        ctx.img = bytes(image)
        ctx.img_sha = _sha256_hex(ctx.img) if ctx.img else ""
        ctx.effective_img = ctx.img
        ctx.effective_sha = ctx.img_sha
        ctx.caps = provider_capabilities(provider)
        return _run_write_pipeline(
            host,
            ctx,
            provider,
            connection,
            rom_definition=rom_definition,
            confirmed=confirmed,
            confirm_token=confirm_token,
            mode=mode,
            checksum_verifier=checksum_verifier,
            ecu_identity=ecu_identity,
            reference_image=reference_image,
            supersessions=supersessions,
            on_progress=on_progress,
        )
    except FlashAbortedError as exc:
        host._set_state("aborted", on_progress=on_progress, message=str(exc))  # noqa: SLF001
        return FlashSessionOutcome(
            ok=False,
            operation="write",
            state="aborted",
            dry_run=eff_policy.dry_run,
            sha256=ctx.effective_sha or ctx.img_sha,
            backup_path=ctx.backup_path,
            compare_report=ctx.compare_report,
            preflight=ctx.preflight,
            blocks_written=ctx.actual_blocks if ctx.past_ponr else (),
            ecu_corrupted_possible=ctx.past_ponr,
            error=str(exc),
        )
    except Exception as exc:  # noqa: BLE001
        host._set_state("error", on_progress=on_progress, message=f"Write failed: {exc}")  # noqa: SLF001
        return FlashSessionOutcome(
            ok=False,
            operation="write",
            state="error",
            dry_run=eff_policy.dry_run,
            sha256=ctx.effective_sha or ctx.img_sha,
            backup_path=ctx.backup_path,
            compare_report=ctx.compare_report,
            preflight=ctx.preflight,
            blocks_written=ctx.actual_blocks if ctx.past_ponr else (),
            ecu_corrupted_possible=ctx.past_ponr,
            error=str(exc),
        )


__all__ = [
    "_FlashMachineHost",
    "_run_post_flash_verify",
    "execute_write_rom",
]
