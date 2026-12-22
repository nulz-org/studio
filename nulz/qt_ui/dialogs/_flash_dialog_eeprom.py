"""ECU identify, Serial EEPROM read/write, and reboot worker operations for FlashDialog."""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, cast

from nulz import logfile as dashboard_log
from nulz.flashing import (
    FlashAbortedError,
    FlashProgress,
    FlashState,
    crc16_ccitt_reflected,
    provider_capabilities,
    save_atomic_backup,
)
from nulz.flashing.engine import _format_size, _probe_live_vbat
from nulz.plugins.api import FlashResult
from nulz.qt_ui.dialogs._flash_confirm_dialogs import coerce_flash_state

if TYPE_CHECKING:
    from nulz.flashing import FlashEcuIdentity
    from nulz.qt_ui.dialogs.flash_dialog import FlashDialog


def _begin_direct_worker_state(
    dlg: FlashDialog,
    *,
    state: FlashState,
    state_label: str,
    with_cancel: bool = False,
) -> tuple[int, threading.Event | None]:
    dlg._op_seq += 1  # noqa: SLF001
    seq = dlg._op_seq  # noqa: SLF001
    cancel_evt = threading.Event() if with_cancel else None
    dlg._cancel_event = cancel_evt  # noqa: SLF001
    dlg._operation_active = True  # noqa: SLF001
    dlg._pending_op_seq = seq  # noqa: SLF001
    dlg._pending_result = None  # noqa: SLF001
    dlg._pending_done = False  # noqa: SLF001
    dlg._op_started_at = time.monotonic()  # noqa: SLF001
    dlg._transfer_state = None  # noqa: SLF001
    dlg._transfer_started_at = 0.0  # noqa: SLF001
    dlg._transfer_start_bytes = 0  # noqa: SLF001
    dlg._current_state = state  # noqa: SLF001
    dlg.state_label.setText(state_label)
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
    return seq, cancel_evt


def _mark_worker_exited(dlg: FlashDialog) -> None:
    with dlg._signal_lock:  # noqa: SLF001
        dlg._worker_running = False  # noqa: SLF001
        if dlg._defer_signal_delete:  # noqa: SLF001
            with contextlib.suppress(RuntimeError):
                dlg._signals.worker_exited.emit()  # noqa: SLF001


def handle_identify_finished(
    dlg: FlashDialog,
    seq: int,
    ident: FlashEcuIdentity | None,
    err: str,
) -> None:
    if dlg._closed:  # noqa: SLF001
        return
    try:
        if err:
            dlg._current_state = "error"  # noqa: SLF001
            dlg.state_label.setText("State: ERROR")
            dlg._append_log(f"Identify ECU failed: {err}")  # noqa: SLF001
            dlg._notify_result("ECU Flasher: Identify failed", err, cue="error")  # noqa: SLF001
        elif ident is not None:
            dlg._refresh_ecu_status_badges(ident, ident.battery_voltage)  # noqa: SLF001
            dlg._run_local_image_audit()  # noqa: SLF001
            dlg._current_state = "complete"  # noqa: SLF001
            dlg.state_label.setText("State: COMPLETE")
            v_str = (
                f", VBAT {ident.battery_voltage:.2f} V" if ident.battery_voltage is not None else ""
            )
            size_str = f", {_format_size(ident.rom_size)}" if ident.rom_size > 0 else ""
            boot_str = " [LOW-ROM BOOTLOADER]" if ident.in_bootloader else ""
            visible_extras = [
                f"{k}={v}" for k, v in (ident.extra or {}).items() if k in {"cal_id", "hw_id"} and v
            ]
            summary = ident.extra.get("summary") if ident.extra else None
            if summary is not None and summary:
                visible_extras.append(summary)
            ext_str = f" · {', '.join(visible_extras)}" if visible_extras else ""
            dlg._append_log(  # noqa: SLF001
                f"ECU identified: {ident.display_id} "
                f"({ident.mcu or '?'}{size_str}{v_str}){boot_str}{ext_str}"
            )
        else:
            dlg._current_state = "idle"  # noqa: SLF001
            dlg.state_label.setText("State: IDLE")
    finally:
        dlg._finish_worker_common(seq, ident)  # noqa: SLF001


def handle_eeprom_finished(
    dlg: FlashDialog,
    seq: int,
    data: bytes | None,
    out_path_str: str,
    err: str,
) -> None:
    if dlg._closed:  # noqa: SLF001
        return
    try:
        if err and err.startswith("ABORTED:"):
            dlg._current_state = "aborted"  # noqa: SLF001
            dlg.state_label.setText("State: ABORTED")
            dlg._append_log(f"Read EEPROM aborted: {err.removeprefix('ABORTED:').strip()}")  # noqa: SLF001
        elif err or data is None:
            dlg._current_state = "error"  # noqa: SLF001
            dlg.state_label.setText("State: ERROR")
            detail = err or "no data returned"
            dlg._append_log(f"Read EEPROM failed: {detail}")  # noqa: SLF001
            dlg._notify_result("ECU Flasher: EEPROM Read failed", detail, cue="error")  # noqa: SLF001
        else:
            dlg.progress_bar.setValue(100)
            dlg._current_state = "complete"  # noqa: SLF001
            dlg.state_label.setText("State: COMPLETE")
            sha = hashlib.sha256(data).hexdigest()
            crc = crc16_ccitt_reflected(data)
            summary = (
                f"EEPROM read complete: {_format_size(len(data))} saved to {out_path_str} "
                f"(SHA-256: {sha[:12]}, CRC-16: 0x{crc:04X})"
            )
            dlg._append_log(summary)  # noqa: SLF001
            dlg._notify_result("ECU Flasher: EEPROM Read complete", summary, cue="flash_done")  # noqa: SLF001
    finally:
        dlg._finish_worker_common(seq, data)  # noqa: SLF001


def handle_eeprom_write_finished(
    dlg: FlashDialog,
    seq: int,
    result: FlashResult | None,
    err: str,
) -> None:
    if dlg._closed:  # noqa: SLF001
        return
    try:
        if err and err.startswith("ABORTED:"):
            dlg._current_state = "aborted"  # noqa: SLF001
            dlg.state_label.setText("State: ABORTED")
            dlg._append_log(f"Write EEPROM aborted: {err.removeprefix('ABORTED:').strip()}")  # noqa: SLF001
            dashboard_log.logger().warning("flasher write_eeprom aborted")
        elif err or result is None or not result.ok:
            dlg._current_state = "error"  # noqa: SLF001
            dlg.state_label.setText("State: ERROR")
            detail = err or (result.detail if result is not None else "unknown EEPROM write error")
            dlg._append_log(f"Write EEPROM failed: {detail}")  # noqa: SLF001
            dashboard_log.logger().error("flasher write_eeprom failed: %s", detail)
            dlg._notify_result("ECU Flasher: EEPROM Write failed", detail, cue="error")  # noqa: SLF001
        else:
            dlg.progress_bar.setValue(100)
            dlg._current_state = "complete"  # noqa: SLF001
            dlg.state_label.setText("State: COMPLETE")
            summary = result.detail or "Write EEPROM complete."
            dlg._append_log(summary)  # noqa: SLF001
            dashboard_log.logger().info("flasher write_eeprom complete")
            dlg._notify_result("ECU Flasher: EEPROM Write complete", summary, cue="flash_done")  # noqa: SLF001
    finally:
        dlg._finish_worker_common(seq, result)  # noqa: SLF001


def handle_reboot_finished(
    dlg: FlashDialog,
    seq: int,
    result: FlashResult | None,
    err: str,
) -> None:
    if dlg._closed:  # noqa: SLF001
        return
    try:
        if err or result is None or not result.ok:
            dlg._current_state = "error"  # noqa: SLF001
            dlg.state_label.setText("State: ERROR")
            detail = err or (result.detail if result is not None else "unknown reboot error")
            dlg._append_log(f"Reboot ECU failed: {detail}")  # noqa: SLF001
            dashboard_log.logger().error("flasher reboot_ecu failed: %s", detail)
            dlg._notify_result("ECU Flasher: Reboot failed", detail, cue="error")  # noqa: SLF001
        else:
            dlg.progress_bar.setValue(100)
            dlg._current_state = "complete"  # noqa: SLF001
            dlg.state_label.setText("State: COMPLETE")
            if "into application" in (result.detail or "").lower():
                dlg.ecu_boot_badge.setVisible(False)
            dlg._append_log(result.detail or "ECU reboot complete.")  # noqa: SLF001
            dashboard_log.logger().info("flasher reboot_ecu complete")
    finally:
        dlg._finish_worker_common(seq, result)  # noqa: SLF001


def _invoke_identify(
    prov_id: str,
    identify_fn: object,
    conn: object,
) -> FlashEcuIdentity | None:
    if not callable(identify_fn):
        raise RuntimeError(f"Provider {prov_id!r} does not support ECU identify.")
    raw_ident = identify_fn(conn)
    return cast("FlashEcuIdentity", raw_ident) if raw_ident is not None else None


def start_identify_op(dlg: FlashDialog) -> bool:
    prov, err = dlg._preflight_guard_check("read")  # noqa: SLF001
    if prov is None or err:
        return False
    tid, channel = dlg._snapshot_transport_selection()  # noqa: SLF001
    seq, _ = _begin_direct_worker_state(dlg, state="preflight", state_label="State: IDENTIFY")
    identify_fn = getattr(prov, "identify_ecu", None)

    def _runner() -> None:
        conn: object = None
        owns = False
        ident: FlashEcuIdentity | None = None
        err_msg = ""
        try:
            conn, owns = dlg._open_connection(prov, transport_id=tid, channel=channel)  # noqa: SLF001
            ident = _invoke_identify(prov.provider_id, identify_fn, conn)
        except Exception as exc:  # noqa: BLE001
            err_msg = str(exc)
        finally:
            dlg._close_connection(conn, owns)  # noqa: SLF001
            dlg._emit_safe(dlg._signals.identify_finished, seq, ident, err_msg)  # noqa: SLF001
            _mark_worker_exited(dlg)

    th = threading.Thread(target=_runner, name=f"nulz-flash-id-{seq}", daemon=True)
    dlg._worker_thread = th  # noqa: SLF001
    th.start()
    return True


def _run_read_eeprom_call(  # noqa: PLR0913
    dlg: FlashDialog,
    prov: object,
    read_eeprom_fn: object,
    conn: object,
    *,
    cancel_evt: threading.Event,
    out_path: Path,
) -> bytes:
    if not callable(read_eeprom_fn):
        raise TypeError("read_eeprom is not callable")
    try:
        params = inspect.signature(read_eeprom_fn).parameters
    except (TypeError, ValueError):
        params = {}
    vbat_probe_ts: list[float] = []
    kwargs: dict[str, object] = {}
    if "on_status" in params:
        kwargs["on_status"] = lambda d, t, m: dlg._on_progress_threadsafe(  # noqa: SLF001
            FlashProgress(
                state="reading",
                bytes_done=d,
                bytes_total=t,
                message=m,
                battery_voltage=_probe_live_vbat(prov, conn, last_hw_probe=vbat_probe_ts),
            )
        )
    else:
        kwargs["on_progress"] = lambda d, t: dlg._on_progress_threadsafe(  # noqa: SLF001
            FlashProgress(
                state="reading",
                bytes_done=d,
                bytes_total=t,
                battery_voltage=_probe_live_vbat(prov, conn, last_hw_probe=vbat_probe_ts),
            )
        )
    if "cancel_check" in params:
        kwargs["cancel_check"] = cancel_evt.is_set
    raw_data = read_eeprom_fn(conn, **kwargs)
    if not isinstance(raw_data, (bytes, bytearray)):
        raise TypeError("read_eeprom did not return bytes")
    data = bytes(raw_data)
    save_atomic_backup(data, out_path, overwrite=True)
    return data


def start_read_eeprom_op(dlg: FlashDialog, output_path: Path | str) -> bool:
    prov, err = dlg._preflight_guard_check("read")  # noqa: SLF001
    if prov is None or err:
        return False
    read_eeprom_fn = getattr(prov, "read_eeprom", None)
    if not callable(read_eeprom_fn):
        dlg._append_log(f"Provider {prov.provider_id!r} does not support Serial EEPROM read.")  # noqa: SLF001
        return False
    out_path = Path(output_path)
    tid, channel = dlg._snapshot_transport_selection()  # noqa: SLF001
    seq, cancel_evt = _begin_direct_worker_state(
        dlg, state="reading", state_label="State: READING EEPROM", with_cancel=True
    )
    if cancel_evt is None:
        return False

    def _runner() -> None:
        conn: object = None
        owns = False
        data: bytes | None = None
        err_msg = ""
        try:
            conn, owns = dlg._open_connection(prov, transport_id=tid, channel=channel)  # noqa: SLF001
            data = _run_read_eeprom_call(
                dlg, prov, read_eeprom_fn, conn, cancel_evt=cancel_evt, out_path=out_path
            )
        except FlashAbortedError as exc:
            err_msg = f"ABORTED: {exc}"
            data = None
        except Exception as exc:  # noqa: BLE001
            if cancel_evt.is_set() or type(exc).__name__.endswith("CancelledError"):
                err_msg = f"ABORTED: {exc}"
            else:
                err_msg = str(exc)
            data = None
        finally:
            dlg._close_connection(conn, owns)  # noqa: SLF001
            dlg._emit_safe(dlg._signals.eeprom_finished, seq, data, str(out_path), err_msg)  # noqa: SLF001
            _mark_worker_exited(dlg)

    th = threading.Thread(target=_runner, name=f"nulz-flash-eep-{seq}", daemon=True)
    dlg._worker_thread = th  # noqa: SLF001
    th.start()
    return True


def _validate_write_eeprom_inputs(
    dlg: FlashDialog,
    payload: bytes,
    bkp_path: Path,
    *,
    expected_eep_size: int,
) -> bool:
    if not payload:
        msg = "WRITE EEPROM blocked: image is empty."
    elif expected_eep_size > 0 and len(payload) != expected_eep_size:
        msg = (
            f"WRITE EEPROM blocked: image must be {expected_eep_size} bytes "
            f"({_format_size(expected_eep_size)}), got {len(payload)}."
        )
    elif bkp_path.exists() or bkp_path.is_symlink():
        msg = f"WRITE EEPROM blocked: backup path already exists ({bkp_path})."
    else:
        return True
    dlg._last_start_error = msg  # noqa: SLF001
    dlg._append_log(msg)  # noqa: SLF001
    return False


def _run_write_eeprom_call(  # noqa: PLR0913
    dlg: FlashDialog,
    prov: object,
    write_eeprom_fn: object,
    conn: object,
    payload: bytes,
    *,
    bkp_path: Path,
    only_changed_pages: bool,
    auto_reboot: bool,
    cancel_evt: threading.Event,
) -> tuple[FlashResult, str]:
    if not callable(write_eeprom_fn):
        raise TypeError("write_eeprom is not callable")
    stage_holder: list[FlashState] = ["preflight"]
    vbat_probe_ts: list[float] = []

    def _on_stage(stage: str) -> None:
        valid: FlashState = (
            coerce_flash_state(stage, default="writing")
            if stage in {"preflight", "backup", "writing", "verifying"}
            else "writing"
        )
        stage_holder[0] = valid
        dlg._on_machine_state_change_threadsafe(valid, active=True)  # noqa: SLF001

    def _on_status(done: int, total: int, msg: str) -> None:
        dlg._on_progress_threadsafe(  # noqa: SLF001
            FlashProgress(
                state=stage_holder[0],
                bytes_done=done,
                bytes_total=total,
                message=msg,
                battery_voltage=_probe_live_vbat(prov, conn, last_hw_probe=vbat_probe_ts),
            )
        )

    try:
        params = inspect.signature(write_eeprom_fn).parameters
    except (TypeError, ValueError):
        params = {}
    call_kwargs: dict[str, object] = {
        "confirmed": True,
        "backup_path": bkp_path,
        "only_changed_pages": bool(only_changed_pages),
        "on_status": _on_status,
        "on_stage": _on_stage,
        "cancel_check": cancel_evt.is_set,
    }
    if "auto_reboot" in params:
        call_kwargs["auto_reboot"] = bool(auto_reboot)
    res = write_eeprom_fn(conn, payload, **call_kwargs)
    result = res if isinstance(res, FlashResult) else FlashResult(ok=bool(res), detail=str(res))
    err_msg = f"ABORTED: {result.detail}" if (not result.ok and cancel_evt.is_set()) else ""
    return result, err_msg


def start_write_eeprom_op(  # noqa: PLR0913
    dlg: FlashDialog,
    image: bytes | bytearray,
    *,
    backup_path: Path | str,
    only_changed_pages: bool = True,
    auto_reboot: bool = False,
    confirmed: bool = True,
) -> bool:
    prov, err = dlg._preflight_guard_check("write")  # noqa: SLF001
    if prov is None or err:
        return False
    if not confirmed:
        msg = "WRITE EEPROM blocked: explicit operator confirmation required."
        dlg._last_start_error = msg  # noqa: SLF001
        dlg._append_log(msg)  # noqa: SLF001
        return False
    write_eeprom_fn = getattr(prov, "write_eeprom", None)
    if not callable(write_eeprom_fn):
        msg = f"Provider {prov.provider_id!r} does not support Serial EEPROM write."
        dlg._last_start_error = msg  # noqa: SLF001
        dlg._append_log(msg)  # noqa: SLF001
        return False
    payload = bytes(image)
    caps = provider_capabilities(prov)
    bkp_path = Path(backup_path)
    if not _validate_write_eeprom_inputs(
        dlg, payload, bkp_path, expected_eep_size=max(0, int(caps.eeprom_size))
    ):
        return False

    tid, channel = dlg._snapshot_transport_selection()  # noqa: SLF001
    seq, cancel_evt = _begin_direct_worker_state(
        dlg, state="preflight", state_label="State: PREFLIGHT", with_cancel=True
    )
    if cancel_evt is None:
        return False

    def _runner() -> None:
        conn: object = None
        owns = False
        result: FlashResult | None = None
        err_msg = ""
        try:
            conn, owns = dlg._open_connection(prov, transport_id=tid, channel=channel)  # noqa: SLF001
            result, err_msg = _run_write_eeprom_call(
                dlg,
                prov,
                write_eeprom_fn,
                conn,
                payload,
                bkp_path=bkp_path,
                only_changed_pages=only_changed_pages,
                auto_reboot=auto_reboot,
                cancel_evt=cancel_evt,
            )
        except FlashAbortedError as exc:
            err_msg = f"ABORTED: {exc}"
            result = FlashResult(ok=False, detail=str(exc))
        except Exception as exc:  # noqa: BLE001
            if cancel_evt.is_set() or type(exc).__name__.endswith("CancelledError"):
                err_msg = f"ABORTED: {exc}"
            else:
                err_msg = str(exc)
            result = FlashResult(ok=False, detail=str(exc))
        finally:
            dlg._close_connection(conn, owns)  # noqa: SLF001
            dlg._emit_safe(dlg._signals.eeprom_write_finished, seq, result, err_msg)  # noqa: SLF001
            _mark_worker_exited(dlg)

    th = threading.Thread(target=_runner, name=f"nulz-flash-eep-wr-{seq}", daemon=True)
    dlg._worker_thread = th  # noqa: SLF001
    th.start()
    return True


def start_reboot_ecu_op(dlg: FlashDialog) -> bool:
    prov, err = dlg._preflight_guard_check("read")  # noqa: SLF001
    if prov is None or err:
        return False
    reboot_fn = getattr(prov, "reboot_ecu", None)
    if not callable(reboot_fn):
        msg = f"Provider {prov.provider_id!r} does not support explicit ECU reboot."
        dlg._last_start_error = msg  # noqa: SLF001
        dlg._append_log(msg)  # noqa: SLF001
        return False
    tid, channel = dlg._snapshot_transport_selection()  # noqa: SLF001
    seq, _ = _begin_direct_worker_state(dlg, state="preflight", state_label="State: REBOOTING ECU")
    dashboard_log.logger().info("flasher reboot_ecu start (provider=%s)", prov.provider_id)

    def _runner() -> None:
        conn: object = None
        owns = False
        result: FlashResult | None = None
        err_msg = ""
        try:
            conn, owns = dlg._open_connection(prov, transport_id=tid, channel=channel)  # noqa: SLF001
            res = reboot_fn(conn)
            result = (
                res if isinstance(res, FlashResult) else FlashResult(ok=bool(res), detail=str(res))
            )
        except Exception as exc:  # noqa: BLE001
            err_msg = str(exc)
            result = FlashResult(ok=False, detail=err_msg)
        finally:
            dlg._close_connection(conn, owns)  # noqa: SLF001
            dlg._emit_safe(dlg._signals.reboot_finished, seq, result, err_msg)  # noqa: SLF001
            _mark_worker_exited(dlg)

    th = threading.Thread(target=_runner, name=f"nulz-flash-reboot-{seq}", daemon=True)
    dlg._worker_thread = th  # noqa: SLF001
    th.start()
    return True
