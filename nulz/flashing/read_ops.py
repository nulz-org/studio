"""Execution stages for ECU ROM read, verify, and compare workflows."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz.flashing.helpers import (
    _atomic_write_bytes,
    _call_verify_rom,
    _compute_block_progress,
    _format_progress_size,
    _format_size,
    _poll_provider_ecu_identity,
    _probe_live_vbat,
    _resolve_final_ecu_identity,
    _sha256_hex,
    _validate_erase_blocks,
    compare_rom_images,
    format_compare_summary,
    provider_capabilities,
)
from nulz.flashing.types import (
    FlashCapabilities,
    FlashEcuIdentity,
    FlashProgress,
    FlashSessionOutcome,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.flashing.write_ops import _FlashMachineHost
    from nulz.plugins.api import FlashProvider, FlashResult


def execute_read_rom(  # noqa: PLR0913
    host: _FlashMachineHost,
    provider: FlashProvider,
    connection: Any,  # noqa: ANN401
    *,
    output_path: Path | str | None,
    on_progress: Callable[[FlashProgress], None] | None,
    prior_id: FlashEcuIdentity | None,
    ident_box: list[FlashEcuIdentity | None],
) -> FlashSessionOutcome:
    """Execute unlocked ECU ROM read and optional atomic save."""
    caps = provider_capabilities(provider)
    if not caps.supports_read:
        host._set_state("error", on_progress=on_progress, message="Provider cannot read ROM.")  # noqa: SLF001
        return FlashSessionOutcome(
            ok=False,
            operation="read",
            state="error",
            error=f"provider {provider.provider_id!r} does not support ROM read",
        )
    host._set_state("preflight", on_progress=on_progress, message="Preparing ROM read...")  # noqa: SLF001
    host._check_cancelled()  # noqa: SLF001

    vbat_probe_ts: list[float] = []
    emitted_ident: list[FlashEcuIdentity | None] = [None]

    def _prog(done: int, total: int) -> None:
        host._check_cancelled()  # noqa: SLF001
        blk_idx, blk_total = _compute_block_progress(done, total, None, caps)
        prog_id = _poll_provider_ecu_identity(provider, prior_id, ident_box, emitted_ident)
        host._set_state(  # noqa: SLF001
            "reading",
            on_progress=on_progress,
            bytes_done=done,
            bytes_total=total,
            block_index=blk_idx,
            block_total=blk_total,
            message=(
                f"Reading ECU ROM "
                f"({_format_progress_size(done)} / {_format_progress_size(total)})..."
            ),
            battery_voltage=_probe_live_vbat(provider, connection, last_hw_probe=vbat_probe_ts),
            ecu_identity=prog_id,
        )

    data = bytes(provider.read_rom(connection, on_progress=_prog))
    host._check_cancelled()  # noqa: SLF001
    if not data:
        raise RuntimeError("ECU returned empty ROM image")
    final_id = _resolve_final_ecu_identity(provider, prior_id, ident_box)
    ident_box[0] = final_id
    digest = _sha256_hex(data)
    saved_path: Path | None = None
    if output_path is not None:
        saved_path = Path(output_path).expanduser()
        _atomic_write_bytes(saved_path, data)
        if _sha256_hex(saved_path.read_bytes()) != digest:
            saved_path.unlink(missing_ok=True)
            raise OSError(f"saved ROM file failed SHA-256 verification: {saved_path}")
    saved_note = f", saved to {saved_path}" if saved_path is not None else ""
    final_blk_idx, final_blk_total = _compute_block_progress(len(data), len(data), None, caps)
    host._set_state(  # noqa: SLF001
        "complete",
        on_progress=on_progress,
        bytes_done=len(data),
        bytes_total=len(data),
        block_index=final_blk_idx,
        block_total=final_blk_total,
        message=(
            f"ROM read complete ({_format_size(len(data))}, SHA-256: {digest[:12]}{saved_note})."
        ),
        battery_voltage=_probe_live_vbat(provider, connection, last_hw_probe=[]),
        ecu_identity=final_id if final_id != emitted_ident[0] else None,
    )
    return FlashSessionOutcome(
        ok=True,
        operation="read",
        state="complete",
        bytes_transferred=len(data),
        sha256=digest,
        rom_bytes=data,
        backup_path=saved_path,
        ecu_identity=final_id,
        detail=f"Read {_format_size(len(data))} (SHA-256: {digest[:12]}{saved_note}).",
    )


def execute_verify_rom(  # noqa: PLR0913
    host: _FlashMachineHost,
    provider: FlashProvider,
    connection: Any,  # noqa: ANN401
    image: bytes | bytearray,
    *,
    on_progress: Callable[[FlashProgress], None] | None,
    prior_id: FlashEcuIdentity | None,
    ident_box: list[FlashEcuIdentity | None],
) -> FlashSessionOutcome:
    """Execute unlocked ECU flash verification against ``image``."""
    caps = provider_capabilities(provider)
    if not caps.supports_verify:
        host._set_state("error", on_progress=on_progress, message="Provider cannot verify ROM.")  # noqa: SLF001
        return FlashSessionOutcome(
            ok=False,
            operation="verify",
            state="error",
            error=f"provider {provider.provider_id!r} does not support ROM verify",
        )
    img = bytes(image)
    if not img:
        raise ValueError("cannot verify an empty image")
    host._set_state("preflight", on_progress=on_progress, message="Preparing ECU verify...")  # noqa: SLF001
    host._check_cancelled()  # noqa: SLF001
    host._set_state(  # noqa: SLF001
        "verifying",
        on_progress=on_progress,
        bytes_done=0,
        bytes_total=len(img),
        message="Verifying ECU flash against target image...",
    )
    host._check_cancelled()  # noqa: SLF001

    vbat_probe_ts: list[float] = []
    emitted_ident: list[FlashEcuIdentity | None] = [None]

    def _ver_prog(done: int, total: int) -> None:
        host._check_cancelled()  # noqa: SLF001
        blk_idx, blk_total = _compute_block_progress(done, total, None, caps)
        prog_id = _poll_provider_ecu_identity(provider, prior_id, ident_box, emitted_ident)
        host._set_state(  # noqa: SLF001
            "verifying",
            on_progress=on_progress,
            bytes_done=done,
            bytes_total=total,
            block_index=blk_idx,
            block_total=blk_total,
            message=(
                f"Verifying ECU flash "
                f"({_format_progress_size(done)} / {_format_progress_size(total)})..."
            ),
            battery_voltage=_probe_live_vbat(provider, connection, last_hw_probe=vbat_probe_ts),
            ecu_identity=prog_id,
        )

    res: FlashResult = _call_verify_rom(provider, connection, img, _ver_prog)
    host._check_cancelled()  # noqa: SLF001
    final_id = _resolve_final_ecu_identity(provider, prior_id, ident_box)
    ident_box[0] = final_id
    digest = res.sha256 or _sha256_hex(img)
    if res.ok:
        final_blk_idx, final_blk_total = _compute_block_progress(len(img), len(img), None, caps)
        host._set_state(  # noqa: SLF001
            "complete",
            on_progress=on_progress,
            bytes_done=res.bytes_transferred or len(img),
            bytes_total=len(img),
            block_index=final_blk_idx,
            block_total=final_blk_total,
            message=res.detail or "ECU flash matches target image.",
            battery_voltage=_probe_live_vbat(provider, connection, last_hw_probe=[]),
            ecu_identity=final_id if final_id != emitted_ident[0] else None,
        )
        return FlashSessionOutcome(
            ok=True,
            operation="verify",
            state="complete",
            bytes_transferred=res.bytes_transferred or len(img),
            sha256=digest,
            ecu_identity=final_id,
            detail=res.detail or "ECU flash verified identical to target image.",
        )
    host._set_state(  # noqa: SLF001
        "error",
        on_progress=on_progress,
        message=res.detail or "ECU flash verification mismatch.",
        ecu_identity=final_id if final_id != emitted_ident[0] else None,
    )
    return FlashSessionOutcome(
        ok=False,
        operation="verify",
        state="error",
        bytes_transferred=res.bytes_transferred,
        sha256=digest,
        ecu_identity=final_id,
        error=res.detail or "ECU flash does not match target image",
    )


def execute_compare_rom(  # noqa: PLR0913
    host: _FlashMachineHost,
    provider: FlashProvider,
    connection: Any,  # noqa: ANN401
    image: bytes | bytearray,
    *,
    block_size: int | None,
    on_progress: Callable[[FlashProgress], None] | None,
    prior_id: FlashEcuIdentity | None,
    ident_box: list[FlashEcuIdentity | None],
) -> FlashSessionOutcome:
    """Execute unlocked ECU ROM readback and diff comparison against ``image``."""
    img = bytes(image)
    if not img:
        raise ValueError("cannot compare against an empty image")
    caps = provider_capabilities(provider)
    if not caps.supports_read:
        host._set_state("error", on_progress=on_progress, message="Provider cannot read ROM.")  # noqa: SLF001
        return FlashSessionOutcome(
            ok=False,
            operation="compare",
            state="error",
            error=f"provider {provider.provider_id!r} does not support ROM read",
        )
    use_erase_blocks = caps.erase_blocks if block_size is None else ()
    eff_block_size = int(block_size) if block_size is not None else caps.block_size
    if use_erase_blocks:
        _validate_erase_blocks(use_erase_blocks)
    elif eff_block_size <= 0:
        raise ValueError(f"block_size must be positive, got {eff_block_size}")
    prog_caps = (
        caps if block_size is None else replace(caps, erase_blocks=(), block_size=eff_block_size)
    )
    host._set_state("preflight", on_progress=on_progress, message="Reading ECU for compare...")  # noqa: SLF001
    host._check_cancelled()  # noqa: SLF001

    vbat_probe_ts: list[float] = []
    emitted_ident: list[FlashEcuIdentity | None] = [None]

    def _prog(done: int, total: int) -> None:
        host._check_cancelled()  # noqa: SLF001
        blk_idx, blk_total = _compute_block_progress(done, total, None, prog_caps)
        prog_id = _poll_provider_ecu_identity(provider, prior_id, ident_box, emitted_ident)
        host._set_state(  # noqa: SLF001
            "verifying",
            on_progress=on_progress,
            bytes_done=done,
            bytes_total=total,
            block_index=blk_idx,
            block_total=blk_total,
            message=(
                f"Reading ECU for compare "
                f"({_format_progress_size(done)} / {_format_progress_size(total)})..."
            ),
            battery_voltage=_probe_live_vbat(provider, connection, last_hw_probe=vbat_probe_ts),
            ecu_identity=prog_id,
        )

    ecu_bytes = bytes(provider.read_rom(connection, on_progress=_prog))
    host._check_cancelled()  # noqa: SLF001
    if not ecu_bytes:
        raise RuntimeError("ECU returned empty ROM image during compare")
    final_id = _resolve_final_ecu_identity(provider, prior_id, ident_box)
    ident_box[0] = final_id
    prot_prefix = max(0, int(caps.protected_prefix_bytes or 0))
    report = compare_rom_images(
        ecu_bytes,
        img,
        block_size=eff_block_size,
        erase_blocks=use_erase_blocks,
        ignore_prefix_bytes=prot_prefix,
    )
    summary = format_compare_summary(report, protected_prefix_bytes=prot_prefix)
    n = len(ecu_bytes)
    final_blk_idx, final_blk_total = _compute_block_progress(n, n, None, prog_caps)
    host._set_state(  # noqa: SLF001
        "complete",
        on_progress=on_progress,
        bytes_done=n,
        bytes_total=n,
        block_index=final_blk_idx,
        block_total=final_blk_total,
        message=summary,
        battery_voltage=_probe_live_vbat(provider, connection, last_hw_probe=[]),
        ecu_identity=final_id if final_id != emitted_ident[0] else None,
    )
    return FlashSessionOutcome(
        ok=True,
        operation="compare",
        state="complete",
        bytes_transferred=n,
        sha256=report.ecu_sha256,
        rom_bytes=ecu_bytes,
        compare_report=report,
        ecu_identity=final_id,
        detail=summary,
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


__all__ = [
    "_run_post_flash_verify",
    "execute_compare_rom",
    "execute_read_rom",
    "execute_verify_rom",
]
