"""ROM flash operations (read, verify, compare, write, recovery) for FlashDialog."""

from __future__ import annotations

import contextlib
import threading
import time
from typing import TYPE_CHECKING

from PySide6.QtWidgets import QApplication

from nulz import logfile as dashboard_log
from nulz.flashing import (
    FlashOperation,
    FlashPolicy,
    FlashProgress,
    FlashSessionOutcome,
    FlashWriteMode,
    compare_rom_images,
    provider_capabilities,
)
from nulz.flashing.constraints import evaluate_planned_blocks_constraints
from nulz.qt_ui.dialogs._flash_confirm_dialogs import _UNSET
from nulz.rom.defs import RomDefinition

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from nulz.plugins.api import FlashProvider
    from nulz.qt_ui.dialogs.flash_dialog import FlashDialog


def on_progress_threadsafe(dlg: FlashDialog, prog: FlashProgress) -> None:
    now = time.monotonic()
    is_boundary = (
        prog.bytes_total <= 0
        or prog.bytes_done <= 0
        or prog.bytes_done >= prog.bytes_total
        or prog.ecu_identity is not None
    )
    with dlg._signal_lock:  # noqa: SLF001
        last = dlg._last_progress_emit  # noqa: SLF001
        block_changed = prog.block_index is not None and (
            last is None or last[2] != prog.block_index
        )
        last_vbat = last[3] if last is not None else None
        vbat_changed = prog.battery_voltage is not None and (
            last_vbat is None or abs(prog.battery_voltage - last_vbat) >= 0.01
        )
        if (
            last is not None
            and last[0] == prog.state
            and not is_boundary
            and not block_changed
            and not vbat_changed
            and (now - last[1]) < 0.04
        ):
            return
        next_vbat = prog.battery_voltage if prog.battery_voltage is not None else last_vbat
        dlg._last_progress_emit = (prog.state, now, prog.block_index, next_vbat)  # noqa: SLF001
    dlg._emit_safe(dlg._signals.progress, prog)  # noqa: SLF001


def begin_worker_op(
    dlg: FlashDialog,
    *,
    operation: FlashOperation,
    target_fn: Callable[[], object],
) -> int:
    dlg._op_seq += 1  # noqa: SLF001
    seq = dlg._op_seq  # noqa: SLF001
    dlg._operation_active = True  # noqa: SLF001
    dlg._pending_op_seq = seq  # noqa: SLF001
    dlg._pending_result = None  # noqa: SLF001
    dlg._pending_done = False  # noqa: SLF001
    dlg._transfer_state = None  # noqa: SLF001
    dlg._transfer_started_at = 0.0  # noqa: SLF001
    dlg._transfer_start_bytes = 0  # noqa: SLF001
    dlg._op_live_vbat = None  # noqa: SLF001
    dlg.progress_bar.setFormat("%p%")
    dlg.progress_bar.setValue(0)
    if dlg._on_flashing_active_changed is not None:  # noqa: SLF001
        dlg._on_flashing_active_changed(True)  # noqa: FBT003, SLF001
    dlg._sync_controls()  # noqa: SLF001

    with dlg._signal_lock:  # noqa: SLF001
        dlg._last_emitted_state = None  # noqa: SLF001
        dlg._last_progress_emit = None  # noqa: SLF001
        dlg._worker_running = True  # noqa: SLF001
    dlg._last_progress_state = None  # noqa: SLF001
    dlg._last_progress_block = None  # noqa: SLF001
    dlg._last_logged_progress_block = None  # noqa: SLF001
    dlg._last_progress_log_line = ""  # noqa: SLF001

    def _runner() -> None:
        try:
            try:
                res = target_fn()
            except Exception as exc:  # noqa: BLE001
                res = FlashSessionOutcome(
                    ok=False, operation=operation, state="error", error=str(exc)
                )
            dlg._emit_safe(dlg._signals.op_finished, seq, res)  # noqa: SLF001
        finally:
            with dlg._signal_lock:  # noqa: SLF001
                dlg._worker_running = False  # noqa: SLF001
                if dlg._defer_signal_delete:  # noqa: SLF001
                    with contextlib.suppress(RuntimeError):
                        dlg._signals.worker_exited.emit()  # noqa: SLF001

    th = threading.Thread(target=_runner, name=f"nulz-flash-{seq}", daemon=True)
    dlg._worker_thread = th  # noqa: SLF001
    th.start()
    return seq


def finish_worker_common(dlg: FlashDialog, seq: int, result: object) -> None:
    dlg._operation_active = False  # noqa: SLF001
    dlg._worker_thread = None  # noqa: SLF001
    dlg._cancel_event = None  # noqa: SLF001
    if dlg._pending_op_seq == seq:  # noqa: SLF001
        dlg._pending_result = result  # noqa: SLF001
        dlg._pending_done = True  # noqa: SLF001
    if dlg._on_flashing_active_changed is not None:  # noqa: SLF001
        dlg._on_flashing_active_changed(dlg._machine.is_active)  # noqa: SLF001
    dlg._sync_controls()  # noqa: SLF001


def await_flash_outcome(
    dlg: FlashDialog,
    operation: FlashOperation,
    started: bool,  # noqa: FBT001
) -> FlashSessionOutcome:
    if not started:
        return FlashSessionOutcome(
            ok=False,
            operation=operation,
            state="error",
            error=dlg._last_start_error or f"{operation} could not be started",  # noqa: SLF001
        )
    res = dlg.wait_for_operation()
    return (
        res
        if isinstance(res, FlashSessionOutcome)
        else FlashSessionOutcome(
            ok=False,
            operation=operation,
            state="error",
            error=f"{operation} operation timed out",
        )
    )


def wait_for_operation_loop(dlg: FlashDialog, timeout_s: float = 30.0) -> object:
    deadline = time.monotonic() + max(0.1, float(timeout_s))
    app = QApplication.instance()
    while not dlg._pending_done and time.monotonic() < deadline:  # noqa: SLF001
        if app is not None:
            app.processEvents()
        time.sleep(0.005)
    if app is not None:
        app.processEvents()
    return dlg._pending_result  # noqa: SLF001


def preflight_guard_check(
    dlg: FlashDialog, operation: FlashOperation
) -> tuple[FlashProvider | None, str]:
    dlg._last_start_error = ""  # noqa: SLF001
    if dlg.is_operation_active:
        msg = "Another flashing operation is already in progress."
        dlg._last_start_error = msg  # noqa: SLF001
        dlg._append_log(msg)  # noqa: SLF001
        return None, msg
    prov = dlg.selected_provider()
    if prov is None:
        msg = f"{operation.upper()} aborted: no flasher provider selected."
        dlg._last_start_error = msg  # noqa: SLF001
        dlg._append_log(msg)  # noqa: SLF001
        return None, msg
    dlg._refresh_bus_conflict_banner()  # noqa: SLF001
    conflict = dlg._bus_conflict_reason(prov)  # noqa: SLF001
    if conflict:
        msg = f"{operation.upper()} blocked by live bus conflict: {conflict}"
        dlg._last_start_error = msg  # noqa: SLF001
        dlg._append_log(msg)  # noqa: SLF001
        return None, msg
    compat = dlg._transport_compatibility_error(prov)  # noqa: SLF001
    if compat:
        msg = f"{operation.upper()} blocked: {compat}"
        dlg._last_start_error = msg  # noqa: SLF001
        dlg._append_log(msg)  # noqa: SLF001
        return None, msg
    return prov, ""


def start_read_op(dlg: FlashDialog, output_path: Path | str | None = None) -> bool:
    prov, err = dlg._preflight_guard_check("read")  # noqa: SLF001
    if prov is None or err:
        return False
    tid, channel = dlg._snapshot_transport_selection()  # noqa: SLF001

    def _work() -> FlashSessionOutcome:
        conn: object = None
        owns = False
        try:
            conn, owns = dlg._open_connection(prov, transport_id=tid, channel=channel)  # noqa: SLF001
            return dlg._machine.read_rom(  # noqa: SLF001
                prov,
                conn,
                output_path=output_path,
                on_progress=dlg._on_progress_threadsafe,  # noqa: SLF001
            )
        except Exception as exc:  # noqa: BLE001
            return FlashSessionOutcome(ok=False, operation="read", state="error", error=str(exc))
        finally:
            dlg._close_connection(conn, owns)  # noqa: SLF001

    dlg._begin_worker(operation="read", target_fn=_work)  # noqa: SLF001
    return True


def start_verify_op(dlg: FlashDialog) -> bool:
    prov, err = dlg._preflight_guard_check("verify")  # noqa: SLF001
    if prov is None or err:
        return False
    payload = dlg._target_image  # noqa: SLF001
    tid, channel = dlg._snapshot_transport_selection()  # noqa: SLF001

    def _work() -> FlashSessionOutcome:
        conn: object = None
        owns = False
        try:
            conn, owns = dlg._open_connection(prov, transport_id=tid, channel=channel)  # noqa: SLF001
            return dlg._machine.verify_rom(  # noqa: SLF001
                prov,
                conn,
                payload,
                on_progress=dlg._on_progress_threadsafe,  # noqa: SLF001
            )
        except Exception as exc:  # noqa: BLE001
            return FlashSessionOutcome(ok=False, operation="verify", state="error", error=str(exc))
        finally:
            dlg._close_connection(conn, owns)  # noqa: SLF001

    dlg._begin_worker(operation="verify", target_fn=_work)  # noqa: SLF001
    return True


def start_compare_op(dlg: FlashDialog) -> bool:
    prov, err = dlg._preflight_guard_check("compare")  # noqa: SLF001
    if prov is None or err:
        return False
    payload = dlg._target_image  # noqa: SLF001
    tid, channel = dlg._snapshot_transport_selection()  # noqa: SLF001

    def _work() -> FlashSessionOutcome:
        conn: object = None
        owns = False
        try:
            conn, owns = dlg._open_connection(prov, transport_id=tid, channel=channel)  # noqa: SLF001
            return dlg._machine.compare_rom(  # noqa: SLF001
                prov,
                conn,
                payload,
                on_progress=dlg._on_progress_threadsafe,  # noqa: SLF001
            )
        except Exception as exc:  # noqa: BLE001
            return FlashSessionOutcome(ok=False, operation="compare", state="error", error=str(exc))
        finally:
            dlg._close_connection(conn, owns)  # noqa: SLF001

    dlg._begin_worker(operation="compare", target_fn=_work)  # noqa: SLF001
    return True


def _check_block_write_constraints(
    dlg: FlashDialog,
    prov: FlashProvider,
    payload: bytes,
    *,
    mode: FlashWriteMode,
    reference_image: bytes | None,
) -> str | None:
    if mode == "full":
        return None
    if dlg._effective_requires_full_write:  # noqa: SLF001
        reason = (
            dlg._effective_full_write_reason  # noqa: SLF001
            or "Full flash write is required; calibration-only block write is blocked."
        )
        return f"WRITE blocked: {reason}"
    wc = dlg._target_write_constraints  # noqa: SLF001
    if (
        reference_image is not None
        and len(reference_image) == len(payload)
        and wc is not None
        and wc.cal_only_blocked_windows
    ):
        caps = provider_capabilities(prov)
        cmp = compare_rom_images(
            reference_image,
            payload,
            block_size=caps.block_size or 0x1000,
            erase_blocks=caps.erase_blocks,
            ignore_prefix_bytes=max(0, int(caps.protected_prefix_bytes)),
        )
        blocked = evaluate_planned_blocks_constraints(
            caps,
            len(payload),
            cmp.differing_blocks,
            wc,
            preflight=None,
        )
        if blocked is not None:
            return f"WRITE blocked: {blocked[0]}"
    return None


def start_write_op(  # noqa: PLR0913
    dlg: FlashDialog,
    *,
    confirmed: bool = True,
    mode: FlashWriteMode = "block",
    reference_image: bytes | None = None,
    policy: FlashPolicy | None = None,
    allow_rom_id_mismatch: bool = False,
    expected_ecu_rom_id: str = "",
) -> bool:
    prov, err = dlg._preflight_guard_check("write")  # noqa: SLF001
    if prov is None or err:
        return False
    if not confirmed:
        msg = "WRITE blocked: explicit operator confirmation required."
        dlg._last_start_error = msg  # noqa: SLF001
        dlg._append_log(msg)  # noqa: SLF001
        return False
    payload = dlg._target_image  # noqa: SLF001
    block_err = _check_block_write_constraints(
        dlg, prov, payload, mode=mode, reference_image=reference_image
    )
    if block_err is not None:
        dlg._last_start_error = block_err  # noqa: SLF001
        dlg._append_log(block_err)  # noqa: SLF001
        return False
    defn = dlg._rom_definition  # noqa: SLF001
    resolution = dlg._target_resolution  # noqa: SLF001
    eff_policy = (
        policy
        if policy is not None
        else dlg.current_policy(
            operation="write",
            allow_rom_id_mismatch=allow_rom_id_mismatch,
            expected_ecu_rom_id=expected_ecu_rom_id,
        )
    )
    dlg._active_write_image = None if eff_policy.dry_run else payload  # noqa: SLF001
    cs_verifier = dlg._checksum_verifier  # noqa: SLF001
    sup_map = dlg._supersessions or None  # noqa: SLF001
    tid, channel = dlg._snapshot_transport_selection()  # noqa: SLF001
    dashboard_log.logger().info(
        "flasher write start (provider=%s, mode=%s, dry_run=%s, cross_flash=%s, size=%d)",
        prov.provider_id,
        mode,
        eff_policy.dry_run,
        eff_policy.allow_rom_id_mismatch,
        len(payload),
    )

    def _work() -> FlashSessionOutcome:
        conn: object = None
        owns = False
        try:
            conn, owns = dlg._open_connection(prov, transport_id=tid, channel=channel)  # noqa: SLF001
            return dlg._machine.write_rom(  # noqa: SLF001
                prov,
                conn,
                payload,
                rom_definition=defn,
                resolution=resolution,
                policy=eff_policy,
                confirmed=True,
                confirm_token="",
                mode=mode,
                checksum_verifier=cs_verifier,
                ecu_identity=None,
                reference_image=reference_image,
                supersessions=sup_map,
                on_progress=dlg._on_progress_threadsafe,  # noqa: SLF001
            )
        except Exception as exc:  # noqa: BLE001
            return FlashSessionOutcome(ok=False, operation="write", state="error", error=str(exc))
        finally:
            dlg._close_connection(conn, owns)  # noqa: SLF001

    dlg._begin_worker(operation="write", target_fn=_work)  # noqa: SLF001
    return True


def _resolve_recovery_payload(
    dlg: FlashDialog,
    backup_image: bytes | None,
    rom_definition: object,
) -> tuple[bytes, RomDefinition | None] | None:
    if backup_image is not None:
        payload = bytes(backup_image)
        if rom_definition is not _UNSET:
            defn = rom_definition if isinstance(rom_definition, RomDefinition) else None
        elif dlg._rom_image_resolver is not None or dlg._rom_definition_resolver is not None:  # noqa: SLF001
            defn = dlg._safe_resolve_definition(payload)  # noqa: SLF001
        else:
            defn = dlg._rom_definition  # noqa: SLF001
        return payload, defn
    if dlg._target_image:  # noqa: SLF001
        if rom_definition is _UNSET:
            defn = dlg._rom_definition  # noqa: SLF001
        else:
            defn = rom_definition if isinstance(rom_definition, RomDefinition) else None
        return dlg._target_image, defn  # noqa: SLF001
    msg = "RECOVERY blocked: no ROM image selected."
    dlg._last_start_error = msg  # noqa: SLF001
    dlg._append_log(msg)  # noqa: SLF001
    return None


def start_recovery_op(
    dlg: FlashDialog,
    backup_image: bytes | None = None,
    *,
    rom_definition: object = _UNSET,
    confirmed: bool = True,
    policy: FlashPolicy | None = None,
) -> bool:
    prov, err = dlg._preflight_guard_check("recovery")  # noqa: SLF001
    if prov is None or err:
        return False
    if not confirmed:
        msg = "RECOVERY blocked: explicit operator confirmation required."
        dlg._last_start_error = msg  # noqa: SLF001
        dlg._append_log(msg)  # noqa: SLF001
        return False
    resolved = _resolve_recovery_payload(dlg, backup_image, rom_definition)
    if resolved is None:
        return False
    payload, defn = resolved
    eff_policy = policy if policy is not None else dlg.current_policy(operation="recovery")
    dlg._active_write_image = None if eff_policy.dry_run else payload  # noqa: SLF001
    cs_verifier = dlg._checksum_verifier  # noqa: SLF001
    tid, channel = dlg._snapshot_transport_selection()  # noqa: SLF001
    dashboard_log.logger().info(
        "flasher recovery start (provider=%s, dry_run=%s, size=%d)",
        prov.provider_id,
        eff_policy.dry_run,
        len(payload),
    )

    def _work() -> FlashSessionOutcome:
        conn: object = None
        owns = False
        try:
            conn, owns = dlg._open_connection(prov, transport_id=tid, channel=channel)  # noqa: SLF001
            return dlg._machine.recover_ecu(  # noqa: SLF001
                prov,
                conn,
                payload,
                rom_definition=defn,
                policy=eff_policy,
                confirmed=True,
                confirm_token="",
                checksum_verifier=cs_verifier,
                ecu_identity=None,
                on_progress=dlg._on_progress_threadsafe,  # noqa: SLF001
            )
        except Exception as exc:  # noqa: BLE001
            return FlashSessionOutcome(
                ok=False, operation="recovery", state="error", error=str(exc)
            )
        finally:
            dlg._close_connection(conn, owns)  # noqa: SLF001

    dlg._begin_worker(operation="recovery", target_fn=_work)  # noqa: SLF001
    return True


def _apply_preflight_outcome(dlg: FlashDialog, outcome: FlashSessionOutcome) -> None:
    pf = outcome.preflight
    live_vbat = dlg._op_live_vbat  # noqa: SLF001
    if pf is not None:
        eff_v = live_vbat if live_vbat is not None else pf.battery_voltage
        if eff_v is None and (pf.ecu_identity is None or pf.ecu_identity.battery_voltage is None):
            dlg._last_voltage = None  # noqa: SLF001
        cross_flash_done = (
            outcome.ok
            and (not outcome.dry_run)
            and outcome.operation == "write"
            and pf.rom_id_mismatch
        )
        # Clear stale pre-flash ECU identity once a live cross-flash succeeds.
        dlg._refresh_ecu_status_badges(None if cross_flash_done else pf.ecu_identity, eff_v)  # noqa: SLF001
        dlg._run_local_image_audit()  # noqa: SLF001
        for chk in pf.checks:
            if chk.code == "rom_supersession":
                if chk.passed:
                    status_tag = "INFO"
                elif not chk.blocking:
                    status_tag = "WARNING"
                else:
                    status_tag = "BLOCKED"
                dlg._append_log(f"Cross-Flash [{status_tag}]: {chk.detail}")  # noqa: SLF001
        if cross_flash_done:
            dlg._append_log(  # noqa: SLF001
                "Cross-flash complete; run 'Identify ECU' to verify the new ECU ROM ID."
            )
        return
    if outcome.ecu_identity is not None:
        eff_v = (
            live_vbat
            if live_vbat is not None
            else (
                outcome.ecu_identity.battery_voltage
                if outcome.ecu_identity.battery_voltage is not None
                else dlg._last_voltage  # noqa: SLF001
            )
        )
        dlg._refresh_ecu_status_badges(outcome.ecu_identity, eff_v)  # noqa: SLF001
        dlg._run_local_image_audit()  # noqa: SLF001


def _apply_write_outcome(dlg: FlashDialog, outcome: FlashSessionOutcome) -> None:
    written_img = dlg._active_write_image  # noqa: SLF001
    dlg._active_write_image = None  # noqa: SLF001
    if not outcome.ok:
        return
    if outcome.rom_bytes is not None:
        dlg._reference_image = outcome.rom_bytes  # noqa: SLF001
        dlg._ecu_baseline_bytes = outcome.rom_bytes  # noqa: SLF001
        return
    prov = dlg.selected_provider()
    caps = provider_capabilities(prov) if prov is not None else None
    prot_prefix = max(0, int(caps.protected_prefix_bytes)) if caps is not None else 0
    if (
        (not outcome.dry_run)
        and outcome.preflight is not None
        and outcome.preflight.rom_id_mismatch
        and prot_prefix > 0
    ):
        dlg._reference_image = None  # noqa: SLF001
        dlg._ecu_baseline_bytes = None  # noqa: SLF001
        return
    if written_img is not None:
        dlg._reference_image = written_img  # noqa: SLF001
        dlg._ecu_baseline_bytes = written_img  # noqa: SLF001


def _apply_op_outcome_state(dlg: FlashDialog, outcome: FlashSessionOutcome) -> None:
    _apply_preflight_outcome(dlg, outcome)
    if outcome.operation == "read" and outcome.ok and outcome.rom_bytes is not None:
        dlg._last_read_bytes = outcome.rom_bytes  # noqa: SLF001
        dlg._last_read_path = outcome.backup_path  # noqa: SLF001
        dlg._prefer_readback_for_builder = True  # noqa: SLF001
        dlg._reference_image = outcome.rom_bytes  # noqa: SLF001
        dlg._ecu_baseline_bytes = outcome.rom_bytes  # noqa: SLF001
    if outcome.operation == "compare" and outcome.compare_report is not None:
        if outcome.ok and outcome.rom_bytes is not None:
            dlg._reference_image = outcome.rom_bytes  # noqa: SLF001
            dlg._ecu_baseline_bytes = outcome.rom_bytes  # noqa: SLF001
        dlg._log_compare_report(outcome.compare_report, log_summary=False)  # noqa: SLF001
    if outcome.operation in {"write", "recovery"}:
        _apply_write_outcome(dlg, outcome)


def _notify_flash_outcome(dlg: FlashDialog, outcome: FlashSessionOutcome) -> None:
    if outcome.state == "aborted":
        return
    op_labels = {
        "read": "ROM Read",
        "write": "ROM Write",
        "verify": "ECU Verify",
        "compare": "ECU Compare",
        "recovery": "ECU Recovery",
    }
    label = op_labels.get(outcome.operation, outcome.operation.upper())
    if outcome.ok:
        body = outcome.detail or f"{label} finished successfully."
        dlg._notify_result(f"ECU Flasher: {label} complete", body, cue="flash_done")  # noqa: SLF001
    else:
        body = outcome.error or f"{label} failed."
        dlg._notify_result(f"ECU Flasher: {label} failed", body, cue="error")  # noqa: SLF001


def handle_op_finished(dlg: FlashDialog, seq: int, outcome: FlashSessionOutcome) -> None:
    if dlg._closed:  # noqa: SLF001
        return
    try:
        dlg._last_outcome = outcome  # noqa: SLF001
        dlg._current_state = outcome.state  # noqa: SLF001
        dlg.state_label.setText(f"State: {outcome.state.upper()}")
        _apply_op_outcome_state(dlg, outcome)
        if outcome.ok:
            dashboard_log.logger().info(
                "flasher %s complete (state=%s)",
                outcome.operation,
                outcome.state,
            )
        elif outcome.error:
            dashboard_log.logger().error(
                "flasher %s failed: %s",
                outcome.operation,
                outcome.error,
            )
            dlg._append_log(f"{outcome.operation.upper()} failed: {outcome.error}")  # noqa: SLF001
            if outcome.ecu_corrupted_possible:
                dlg._append_log(  # noqa: SLF001
                    "CRITICAL: Flash erase/write was interrupted. "
                    "Do not turn off ignition; run Recover ECU with a full stock ROM image."
                )
        _notify_flash_outcome(dlg, outcome)
    finally:
        dlg._finish_worker_common(seq, outcome)  # noqa: SLF001
