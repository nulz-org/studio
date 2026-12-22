"""Execution stages for fail-closed ECU ROM recovery workflows."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from nulz.flashing.helpers import (
    _as_flash_result,
    _compute_block_progress,
    _format_progress_size,
    _probe_live_vbat,
    _sha256_hex,
    _total_blocks_for_image,
    _validate_erase_blocks,
    provider_capabilities,
)
from nulz.flashing.types import (
    FlashAbortedError,
    FlashCapabilities,
    FlashEcuIdentity,
    FlashPolicy,
    FlashPreflightReport,
    FlashProgress,
    FlashSessionOutcome,
)
from nulz.flashing.write_ops import _FlashMachineHost, _run_post_flash_verify

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.plugins.api import FlashProvider
    from nulz.rom.checksums import ChecksumReport
    from nulz.rom.defs import RomDefinition


@dataclass
class _RecoveryContext:
    img: bytes = b""
    img_sha: str = ""
    caps: FlashCapabilities = field(default_factory=FlashCapabilities)
    eff_policy: FlashPolicy = field(default_factory=FlashPolicy)
    preflight: FlashPreflightReport | None = None
    all_blocks: tuple[int, ...] = ()
    past_ponr: bool = False


def _execute_live_recovery(
    host: _FlashMachineHost,
    ctx: _RecoveryContext,
    provider: FlashProvider,
    connection: Any,  # noqa: ANN401
    on_progress: Callable[[FlashProgress], None] | None,
) -> FlashSessionOutcome:
    img = ctx.img
    caps = ctx.caps
    all_blocks = ctx.all_blocks
    ctx.past_ponr = True
    host._set_state(  # noqa: SLF001
        "recovering",
        on_progress=on_progress,
        bytes_done=0,
        bytes_total=len(img),
        message="Restoring backup image to ECU (do not interrupt)...",
    )
    vbat_probe_ts: list[float] = []

    def _rec_prog(done: int, total: int) -> None:
        blk_idx, blk_total = _compute_block_progress(done, total, all_blocks, caps)
        host._set_state(  # noqa: SLF001
            "recovering",
            on_progress=on_progress,
            bytes_done=done,
            bytes_total=total,
            block_index=blk_idx,
            block_total=blk_total,
            message=(
                f"Recovering ECU flash "
                f"({_format_progress_size(done)} / {_format_progress_size(total)})..."
            ),
            battery_voltage=_probe_live_vbat(provider, connection, last_hw_probe=vbat_probe_ts),
        )

    recover_fn = getattr(provider, "recover_ecu", None)
    if callable(recover_fn):
        res = _as_flash_result(
            recover_fn(connection, img, confirmed=True, on_progress=_rec_prog),
            "recover_ecu",
        )
    else:
        res = _as_flash_result(
            provider.write_rom(connection, img, confirmed=True, on_progress=_rec_prog),
            "write_rom",
        )
    if not res.ok:
        corrupted = res.ecu_modified is not False
        host._set_state(  # noqa: SLF001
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
            sha256=ctx.img_sha,
            preflight=ctx.preflight,
            blocks_written=all_blocks if corrupted else (),
            ecu_corrupted_possible=corrupted,
            error=res.detail or "ECU recovery write failed",
        )

    verified = False
    if ctx.eff_policy.verify_after_write:
        vres = _run_post_flash_verify(
            host,
            provider,
            connection,
            img,
            caps=caps,
            vbat_probe_ts=vbat_probe_ts,
            label="recovery",
            on_progress=on_progress,
        )
        if not vres.ok:
            host._set_state(  # noqa: SLF001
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
                sha256=ctx.img_sha,
                preflight=ctx.preflight,
                blocks_written=all_blocks,
                ecu_corrupted_possible=True,
                error=f"post-recovery verification failed: {vres.detail}",
            )
        verified = True

    rec_msg = (
        "ECU recovery complete and verified."
        if verified
        else (res.detail if caps.self_verifying_write and res.detail else "ECU recovery complete.")
    )
    host._set_state(  # noqa: SLF001
        "complete",
        on_progress=on_progress,
        bytes_done=len(img),
        bytes_total=len(img),
        block_index=len(all_blocks) if all_blocks else None,
        block_total=len(all_blocks) if all_blocks else None,
        message=rec_msg,
        battery_voltage=_probe_live_vbat(provider, connection, last_hw_probe=[]),
    )
    return FlashSessionOutcome(
        ok=True,
        operation="recovery",
        state="complete",
        dry_run=False,
        bytes_transferred=res.bytes_transferred or len(img),
        sha256=ctx.img_sha,
        preflight=ctx.preflight,
        blocks_written=all_blocks,
        detail=res.detail or rec_msg,
    )


def _run_recovery_pipeline(  # noqa: PLR0913
    host: _FlashMachineHost,
    ctx: _RecoveryContext,
    provider: FlashProvider,
    connection: Any,  # noqa: ANN401
    *,
    rom_definition: RomDefinition | None,
    confirmed: bool,
    confirm_token: str,
    checksum_verifier: Callable[[bytes], ChecksumReport | bool] | None,
    ecu_identity: FlashEcuIdentity | None,
    on_progress: Callable[[FlashProgress], None] | None,
) -> FlashSessionOutcome:
    eff_policy = ctx.eff_policy
    caps = ctx.caps
    img = ctx.img
    host._set_state(  # noqa: SLF001
        "preflight", on_progress=on_progress, message="Running recovery preflight..."
    )
    host._check_cancelled()  # noqa: SLF001
    # On live recovery never trust stale cached voltage or ECU identity.
    live_ident = ecu_identity if eff_policy.dry_run else None
    ctx.preflight = host._preflight_write_unlocked(  # noqa: SLF001
        provider,
        connection,
        img,
        rom_definition=rom_definition,
        policy=eff_policy,
        confirmed=confirmed,
        confirm_token=confirm_token,
        operation="recovery",
        checksum_verifier=checksum_verifier,
        ecu_identity=live_ident,
    )
    if not ctx.preflight.passed:
        reasons = "; ".join(f"{c.code}: {c.detail}" for c in ctx.preflight.blocking_failures)
        host._set_state(  # noqa: SLF001
            "error",
            on_progress=on_progress,
            message=f"Recovery preflight blocked: {reasons}",
        )
        return FlashSessionOutcome(
            ok=False,
            operation="recovery",
            state="error",
            dry_run=eff_policy.dry_run,
            sha256=ctx.img_sha,
            preflight=ctx.preflight,
            error=f"recovery preflight failed: {reasons}",
        )

    if caps.erase_blocks:
        _validate_erase_blocks(caps.erase_blocks, expected_size=len(img), require_contiguous=True)
    elif caps.block_size <= 0:
        raise ValueError(f"invalid provider block_size={caps.block_size}")
    total_blocks = _total_blocks_for_image(
        len(img), block_size=caps.block_size, erase_blocks=caps.erase_blocks
    )
    ctx.all_blocks = tuple(range(total_blocks))
    host._check_cancelled()  # noqa: SLF001

    if eff_policy.dry_run:
        host._set_state(  # noqa: SLF001
            "recovering",
            on_progress=on_progress,
            bytes_done=len(img),
            bytes_total=len(img),
            block_index=total_blocks,
            block_total=total_blocks,
            message=f"[DRY-RUN] Simulated full ECU recovery ({len(img)} bytes).",
        )
        host._set_state(  # noqa: SLF001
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
            sha256=ctx.img_sha,
            preflight=ctx.preflight,
            blocks_written=ctx.all_blocks,
            detail="Dry-run recovery simulation passed.",
        )

    return _execute_live_recovery(host, ctx, provider, connection, on_progress)


def execute_recover_ecu(  # noqa: PLR0913
    host: _FlashMachineHost,
    provider: FlashProvider,
    connection: Any,  # noqa: ANN401
    backup_image: bytes | bytearray,
    *,
    rom_definition: RomDefinition | None = None,
    policy: FlashPolicy | None = None,
    confirmed: bool = False,
    confirm_token: str = "",
    checksum_verifier: Callable[[bytes], ChecksumReport | bool] | None = None,
    ecu_identity: FlashEcuIdentity | None = None,
    reference_image: bytes | bytearray | None = None,
    on_progress: Callable[[FlashProgress], None] | None = None,
) -> FlashSessionOutcome:
    """Run the full fail-closed recovery pipeline inside an already-locked state machine."""
    _ = reference_image
    eff_policy = policy if policy is not None else FlashPolicy()
    ctx = _RecoveryContext(eff_policy=eff_policy)
    try:
        ctx.img = bytes(backup_image)
        ctx.img_sha = _sha256_hex(ctx.img) if ctx.img else ""
        ctx.caps = provider_capabilities(provider)
        return _run_recovery_pipeline(
            host,
            ctx,
            provider,
            connection,
            rom_definition=rom_definition,
            confirmed=confirmed,
            confirm_token=confirm_token,
            checksum_verifier=checksum_verifier,
            ecu_identity=ecu_identity,
            on_progress=on_progress,
        )
    except FlashAbortedError as exc:
        host._set_state("aborted", on_progress=on_progress, message=str(exc))  # noqa: SLF001
        return FlashSessionOutcome(
            ok=False,
            operation="recovery",
            state="aborted",
            dry_run=eff_policy.dry_run,
            sha256=ctx.img_sha,
            preflight=ctx.preflight,
            blocks_written=ctx.all_blocks if ctx.past_ponr else (),
            ecu_corrupted_possible=ctx.past_ponr,
            error=str(exc),
        )
    except Exception as exc:  # noqa: BLE001
        host._set_state("error", on_progress=on_progress, message=f"Recovery failed: {exc}")  # noqa: SLF001
        return FlashSessionOutcome(
            ok=False,
            operation="recovery",
            state="error",
            dry_run=eff_policy.dry_run,
            sha256=ctx.img_sha,
            preflight=ctx.preflight,
            blocks_written=ctx.all_blocks if ctx.past_ponr else (),
            ecu_corrupted_possible=ctx.past_ponr,
            error=str(exc),
        )


__all__ = ["execute_recover_ecu"]
