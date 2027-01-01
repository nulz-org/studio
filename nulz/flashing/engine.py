"""Fail-closed flashing state machine, preflight gates, diffing, and atomic backups."""

from __future__ import annotations

import contextlib
import threading
import time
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
    _probe_battery_voltage,
    _probe_ecu_identity,
    _probe_live_vbat,
    _read_provider_ecu_identity,
    _resolve_error_ecu_identity,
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
from nulz.flashing.read_ops import (
    execute_compare_rom,
    execute_read_rom,
    execute_verify_rom,
)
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
    from pathlib import Path

    from nulz_studio_sdk.rom_overlays import RomImageResolution

    from nulz.plugins.api import FlashProvider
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
                resolution=resolution,
                reference_image=reference_image,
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
        return evaluate_preflight(
            provider,
            connection,
            image,
            checksum_registry=self._checksum_registry,
            rom_definition=rom_definition,
            resolution=resolution,
            reference_image=reference_image,
            policy=policy,
            confirmed=confirmed,
            confirm_token=confirm_token,
            operation=operation,
            checksum_verifier=checksum_verifier,
            ecu_identity=ecu_identity,
            supersessions=supersessions,
            write_mode=write_mode,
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
            return execute_read_rom(
                self,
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
            return execute_verify_rom(
                self,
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
            return execute_compare_rom(
                self,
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
        resolution: RomImageResolution | None = None,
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
                resolution=resolution,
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
