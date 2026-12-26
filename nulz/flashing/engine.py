"""Fail-closed flashing state machine, preflight gates, diffing, and atomic backups."""

from __future__ import annotations

import contextlib
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nulz import analytics as dashboard_analytics
from nulz.flashing.helpers import (
    _atomic_write_bytes,
    _block_index_for_offset,
    _call_verify_rom,
    _check_backup_dir_writable,
    _compute_block_progress,
    _extract_embedded_rom_id,
    _format_progress_size,
    _format_size,
    _ids_compatible,
    _parse_finite_voltage,
    _poll_provider_ecu_identity,
    _probe_battery_voltage,
    _probe_ecu_identity,
    _probe_live_vbat,
    _read_provider_ecu_identity,
    _resolve_error_ecu_identity,
    _resolve_final_ecu_identity,
    _sha256_hex,
    _strip_protected_stock_prefix,
    _total_blocks_for_image,
    _validate_erase_blocks,
    _verify_writable_image_checksums,
    compare_rom_images,
    format_advisory_supersession,
    format_unknown_cross_flash_warning,
    provider_capabilities,
    resolve_advisory_supersession,
    write_atomic_backup,
)
from nulz.flashing.preflight import evaluate_preflight
from nulz.flashing.recover_ops import execute_recover_ecu
from nulz.flashing.types import (
    FlashAbortedError,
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
    is_point_of_no_return_state,
)
from nulz.flashing.write_ops import execute_write_rom

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from nulz.plugins.api import FlashProvider, FlashResult
    from nulz.rom.checksums import ChecksumRegistry, ChecksumReport
    from nulz.rom.defs import RomDefinition, RomSupersession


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

    @property
    def is_point_of_no_return(self) -> bool:
        return is_point_of_no_return_state(self.state)

    def abort(self) -> None:
        """Signal the active flashing operation to abort at the next safe checkpoint."""
        self._cancel_event.set()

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
        ecu_identity: FlashEcuIdentity | None = None,
    ) -> None:
        with self._state_lock:
            self._state = new_state
        if self._on_state_change is not None:
            with contextlib.suppress(Exception):
                self._on_state_change(new_state, is_active_flash_state(new_state))
        if on_progress is not None:
            with contextlib.suppress(Exception):
                on_progress(
                    FlashProgress(
                        state=new_state,
                        bytes_done=bytes_done,
                        bytes_total=bytes_total,
                        block_index=block_index,
                        block_total=block_total,
                        message=message,
                        battery_voltage=battery_voltage,
                        ecu_identity=ecu_identity,
                    )
                )

    def _ensure_terminal_state(self) -> None:
        if is_active_flash_state(self.state):
            self._set_state("error", message="Flashing operation terminated unexpectedly.")

    def _check_cancelled(self) -> None:
        if self._cancel_event.is_set():
            raise FlashAbortedError("operation cancelled by operator")

    def preflight_write(  # noqa: PLR0913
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
    ) -> FlashPreflightReport:
        """Evaluate every fail-closed preflight safety gate without touching ECU flash."""
        if not self._op_lock.acquire(blocking=False):
            img = bytes(image)
            img_sha = _sha256_hex(img) if img else ""
            return FlashPreflightReport(
                passed=False,
                operation=operation,
                checks=(
                    FlashPreflightCheck(
                        code="operation_busy",
                        passed=False,
                        blocking=True,
                        detail="Another flashing operation is already in progress.",
                    ),
                ),
                image_size=len(img),
                image_sha256=img_sha,
            )
        try:
            report = self._preflight_write_unlocked(
                provider,
                connection,
                image,
                rom_definition=rom_definition,
                policy=policy,
                confirmed=confirmed,
                confirm_token=confirm_token,
                operation=operation,
                checksum_verifier=checksum_verifier,
                ecu_identity=ecu_identity,
                supersessions=supersessions,
                write_mode=write_mode,
            )
            blockers = [c.code for c in report.checks if not c.passed]
            dashboard_analytics.track_flash_preflight(
                operation=operation,
                provider_id=provider.provider_id,
                passed=report.passed,
                blocker_codes=blockers,
            )
            return report
        finally:
            self._op_lock.release()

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
    ) -> FlashPreflightReport:
        return evaluate_preflight(
            provider,
            connection,
            image,
            checksum_registry=self._checksum_registry,
            rom_definition=rom_definition,
            policy=policy,
            confirmed=confirmed,
            confirm_token=confirm_token,
            operation=operation,
            checksum_verifier=checksum_verifier,
            ecu_identity=ecu_identity,
            supersessions=supersessions,
            write_mode=write_mode,
        )

    def _read_rom_unlocked(  # noqa: PLR0913
        self,
        provider: FlashProvider,
        connection: Any,  # noqa: ANN401
        *,
        output_path: Path | str | None,
        on_progress: Callable[[FlashProgress], None] | None,
        prior_id: FlashEcuIdentity | None,
        ident_box: list[FlashEcuIdentity | None],
    ) -> FlashSessionOutcome:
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

        vbat_probe_ts: list[float] = []
        emitted_ident: list[FlashEcuIdentity | None] = [None]

        def _prog(done: int, total: int) -> None:
            self._check_cancelled()
            blk_idx, blk_total = _compute_block_progress(done, total, None, caps)
            prog_id = _poll_provider_ecu_identity(provider, prior_id, ident_box, emitted_ident)
            self._set_state(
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
        self._check_cancelled()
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
        self._set_state(
            "complete",
            on_progress=on_progress,
            bytes_done=len(data),
            bytes_total=len(data),
            block_index=final_blk_idx,
            block_total=final_blk_total,
            message=(
                f"ROM read complete ({_format_size(len(data))}, "
                f"SHA-256: {digest[:12]}{saved_note})."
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

    def read_rom(
        self,
        provider: FlashProvider,
        connection: Any,  # noqa: ANN401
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
        prior_id = _read_provider_ecu_identity(provider)
        ident_box: list[FlashEcuIdentity | None] = [None]
        try:
            return self._read_rom_unlocked(
                provider,
                connection,
                output_path=output_path,
                on_progress=on_progress,
                prior_id=prior_id,
                ident_box=ident_box,
            )
        except FlashAbortedError as exc:
            err_id = _resolve_error_ecu_identity(provider, prior_id, ident_box)
            self._set_state("aborted", on_progress=on_progress, message=str(exc))
            return FlashSessionOutcome(
                ok=False, operation="read", state="aborted", ecu_identity=err_id, error=str(exc)
            )
        except Exception as exc:  # noqa: BLE001
            err_id = _resolve_error_ecu_identity(provider, prior_id, ident_box)
            self._set_state("error", on_progress=on_progress, message=f"Read failed: {exc}")
            return FlashSessionOutcome(
                ok=False, operation="read", state="error", ecu_identity=err_id, error=str(exc)
            )
        finally:
            self._ensure_terminal_state()
            self._op_lock.release()

    def _verify_rom_unlocked(  # noqa: PLR0913
        self,
        provider: FlashProvider,
        connection: Any,  # noqa: ANN401
        image: bytes | bytearray,
        *,
        on_progress: Callable[[FlashProgress], None] | None,
        prior_id: FlashEcuIdentity | None,
        ident_box: list[FlashEcuIdentity | None],
    ) -> FlashSessionOutcome:
        caps = provider_capabilities(provider)
        if not caps.supports_verify:
            self._set_state("error", on_progress=on_progress, message="Provider cannot verify ROM.")
            return FlashSessionOutcome(
                ok=False,
                operation="verify",
                state="error",
                error=f"provider {provider.provider_id!r} does not support ROM verify",
            )
        img = bytes(image)
        if not img:
            raise ValueError("cannot verify an empty image")
        self._set_state("preflight", on_progress=on_progress, message="Preparing ECU verify...")
        self._check_cancelled()
        self._set_state(
            "verifying",
            on_progress=on_progress,
            bytes_done=0,
            bytes_total=len(img),
            message="Verifying ECU flash against target image...",
        )
        self._check_cancelled()

        vbat_probe_ts: list[float] = []
        emitted_ident: list[FlashEcuIdentity | None] = [None]

        def _ver_prog(done: int, total: int) -> None:
            self._check_cancelled()
            blk_idx, blk_total = _compute_block_progress(done, total, None, caps)
            prog_id = _poll_provider_ecu_identity(provider, prior_id, ident_box, emitted_ident)
            self._set_state(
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
        self._check_cancelled()
        final_id = _resolve_final_ecu_identity(provider, prior_id, ident_box)
        ident_box[0] = final_id
        digest = res.sha256 or _sha256_hex(img)
        if res.ok:
            final_blk_idx, final_blk_total = _compute_block_progress(len(img), len(img), None, caps)
            self._set_state(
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
        self._set_state(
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

    def verify_rom(
        self,
        provider: FlashProvider,
        connection: Any,  # noqa: ANN401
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
        prior_id = _read_provider_ecu_identity(provider)
        ident_box: list[FlashEcuIdentity | None] = [None]
        try:
            return self._verify_rom_unlocked(
                provider,
                connection,
                image,
                on_progress=on_progress,
                prior_id=prior_id,
                ident_box=ident_box,
            )
        except FlashAbortedError as exc:
            err_id = _resolve_error_ecu_identity(provider, prior_id, ident_box)
            self._set_state("aborted", on_progress=on_progress, message=str(exc))
            return FlashSessionOutcome(
                ok=False, operation="verify", state="aborted", ecu_identity=err_id, error=str(exc)
            )
        except Exception as exc:  # noqa: BLE001
            err_id = _resolve_error_ecu_identity(provider, prior_id, ident_box)
            self._set_state("error", on_progress=on_progress, message=f"Verify failed: {exc}")
            return FlashSessionOutcome(
                ok=False, operation="verify", state="error", ecu_identity=err_id, error=str(exc)
            )
        finally:
            self._ensure_terminal_state()
            self._op_lock.release()

    def _compare_rom_unlocked(  # noqa: PLR0913
        self,
        provider: FlashProvider,
        connection: Any,  # noqa: ANN401
        image: bytes | bytearray,
        *,
        block_size: int | None,
        on_progress: Callable[[FlashProgress], None] | None,
        prior_id: FlashEcuIdentity | None,
        ident_box: list[FlashEcuIdentity | None],
    ) -> FlashSessionOutcome:
        img = bytes(image)
        if not img:
            raise ValueError("cannot compare against an empty image")
        caps = provider_capabilities(provider)
        if not caps.supports_read:
            self._set_state("error", on_progress=on_progress, message="Provider cannot read ROM.")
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
            caps
            if block_size is None
            else replace(caps, erase_blocks=(), block_size=eff_block_size)
        )
        self._set_state("preflight", on_progress=on_progress, message="Reading ECU for compare...")
        self._check_cancelled()

        vbat_probe_ts: list[float] = []
        emitted_ident: list[FlashEcuIdentity | None] = [None]

        def _prog(done: int, total: int) -> None:
            self._check_cancelled()
            blk_idx, blk_total = _compute_block_progress(done, total, None, prog_caps)
            prog_id = _poll_provider_ecu_identity(provider, prior_id, ident_box, emitted_ident)
            self._set_state(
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
        self._check_cancelled()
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
        summary = (
            "ECU flash and target image are byte-identical."
            if report.identical
            else (
                f"{report.differing_bytes} byte(s) differ across "
                f"{len(report.differing_blocks)} erase block(s): "
                + ", ".join(str(b) for b in report.differing_blocks)
            )
        )
        final_blk_idx, final_blk_total = _compute_block_progress(
            len(ecu_bytes), len(ecu_bytes), None, prog_caps
        )
        self._set_state(
            "complete",
            on_progress=on_progress,
            bytes_done=len(ecu_bytes),
            bytes_total=len(ecu_bytes),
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
            bytes_transferred=len(ecu_bytes),
            sha256=report.ecu_sha256,
            rom_bytes=ecu_bytes,
            compare_report=report,
            ecu_identity=final_id,
            detail=summary,
        )

    def compare_rom(
        self,
        provider: FlashProvider,
        connection: Any,  # noqa: ANN401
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
        prior_id = _read_provider_ecu_identity(provider)
        ident_box: list[FlashEcuIdentity | None] = [None]
        try:
            return self._compare_rom_unlocked(
                provider,
                connection,
                image,
                block_size=block_size,
                on_progress=on_progress,
                prior_id=prior_id,
                ident_box=ident_box,
            )
        except FlashAbortedError as exc:
            err_id = _resolve_error_ecu_identity(provider, prior_id, ident_box)
            self._set_state("aborted", on_progress=on_progress, message=str(exc))
            return FlashSessionOutcome(
                ok=False, operation="compare", state="aborted", ecu_identity=err_id, error=str(exc)
            )
        except Exception as exc:  # noqa: BLE001
            err_id = _resolve_error_ecu_identity(provider, prior_id, ident_box)
            self._set_state("error", on_progress=on_progress, message=f"Compare failed: {exc}")
            return FlashSessionOutcome(
                ok=False, operation="compare", state="error", ecu_identity=err_id, error=str(exc)
            )
        finally:
            self._ensure_terminal_state()
            self._op_lock.release()

    def write_rom(  # noqa: PLR0913
        self,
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
        """Execute a fail-closed ECU write (block or full) with mandatory preflight and backup."""
        if not self._op_lock.acquire(blocking=False):
            return FlashSessionOutcome(
                ok=False,
                operation="write",
                state=self.state,
                error="another flashing operation is already in progress",
            )
        self._cancel_event.clear()
        started_at = time.monotonic()
        prov_id = dashboard_analytics.sanitize_provider_id(provider.provider_id)
        dashboard_analytics.track(
            "flash_started", {"operation": "write", "provider": prov_id, "write_mode": mode}
        )
        try:
            outcome = execute_write_rom(
                self,
                provider,
                connection,
                image,
                rom_definition=rom_definition,
                policy=policy,
                confirmed=confirmed,
                confirm_token=confirm_token,
                mode=mode,
                checksum_verifier=checksum_verifier,
                ecu_identity=ecu_identity,
                reference_image=reference_image,
                supersessions=supersessions,
                on_progress=on_progress,
            )
            res_str = (
                "ok" if outcome.ok else ("cancelled" if outcome.state == "aborted" else "failed")
            )
            dashboard_analytics.track_flash_finished(
                operation="write",
                provider_id=provider.provider_id,
                outcome=res_str,
                duration_sec=round(time.monotonic() - started_at),
                write_mode=mode,
            )
            return outcome
        finally:
            self._ensure_terminal_state()
            self._op_lock.release()

    def recover_ecu(  # noqa: PLR0913
        self,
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
        """Recover an ECU from a verified backup image (skips readback of corrupted flash)."""
        if not self._op_lock.acquire(blocking=False):
            return FlashSessionOutcome(
                ok=False,
                operation="recovery",
                state=self.state,
                error="another flashing operation is already in progress",
            )
        self._cancel_event.clear()
        try:
            return execute_recover_ecu(
                self,
                provider,
                connection,
                backup_image,
                rom_definition=rom_definition,
                policy=policy,
                confirmed=confirmed,
                confirm_token=confirm_token,
                checksum_verifier=checksum_verifier,
                ecu_identity=ecu_identity,
                reference_image=reference_image,
                on_progress=on_progress,
            )
        finally:
            self._ensure_terminal_state()
            self._op_lock.release()


__all__ = [
    "FlashStateMachine",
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
    "compare_rom_images",
    "expected_confirmation_token",
    "format_advisory_supersession",
    "format_unknown_cross_flash_warning",
    "provider_capabilities",
    "resolve_advisory_supersession",
    "write_atomic_backup",
]
