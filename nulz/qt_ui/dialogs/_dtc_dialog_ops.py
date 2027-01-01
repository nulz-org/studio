"""Async worker and synchronous read/freeze/clear operations for DtcManagerDialog."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker

from nulz import analytics as dashboard_analytics
from nulz.diagnostics import (
    DiagnosticsProvider,
    DiagnosticTargetSpec,
    format_diagnostic_error,
)
from nulz.qt_ui.dialogs._dtc_clear_all import run_clear_all_targets
from nulz.qt_ui.dialogs._dtc_dialog_transport import (
    acquire_bus_lease,
    bus_exclusive_lease,
    release_bus_lease,
    run_scan_all_targets_detailed,
)
from nulz.qt_ui.dialogs._ecu_tools_ops import capture_session_id, run_with_borrowed_session

if TYPE_CHECKING:
    import threading
    from collections.abc import Callable
    from typing import Literal

    from nulz.protocols.base import DtcEntry
    from nulz.qt_ui.dialogs.dtc_manager_dialog import DtcManagerDialog


def _start_target_worker(
    dlg: DtcManagerDialog,
    fn: Callable[[int, threading.Event], Callable[[], None]],
    *,
    cancellable: bool = False,
    cancel_target: Literal["read", "clear"] | None = None,
    initial_status: str = "",
) -> None:
    if dlg._worker_busy:  # noqa: SLF001
        return
    owner = acquire_bus_lease(dlg.controller, "dtc_manager:worker")
    worker_entered = False

    def _wrapped(op_id: int, cancel_ev: threading.Event) -> None:
        nonlocal worker_entered
        worker_entered = True
        try:
            emit_fn = fn(op_id, cancel_ev)
        finally:
            release_bus_lease(dlg.controller, owner)
        emit_fn()

    try:
        dlg._start_worker(  # noqa: SLF001
            _wrapped,
            cancellable=cancellable,
            cancel_target=cancel_target,
            initial_status=initial_status,
        )
    except Exception:
        if not worker_entered:
            release_bus_lease(dlg.controller, owner)
        raise


def _live_conflict_reason(dlg: DtcManagerDialog) -> str:
    return (
        (dlg._live_bus_conflict_provider() or "").strip()  # noqa: SLF001
        if callable(dlg._live_bus_conflict_provider)  # noqa: SLF001
        else ""
    )


def _ensure_not_bus_exclusive(dlg: DtcManagerDialog) -> bool:
    if bool(getattr(dlg.controller, "bus_exclusive_active", False)):
        reason = _live_conflict_reason(dlg)
        detail = f" ({reason})" if reason else ""
        dlg._set_status(  # noqa: SLF001
            f"Adapter is busy with an exclusive bus operation{detail}. Wait for it to finish first."
        )
        return False
    return True


def ensure_bus_available(dlg: DtcManagerDialog) -> bool:
    if not _ensure_not_bus_exclusive(dlg):
        return False
    reason = _live_conflict_reason(dlg)
    if not reason:
        return True
    if not callable(dlg._on_disconnect_live_bus):  # noqa: SLF001
        dlg._set_status(f"Adapter is busy ({reason}). Stop live capture first.")  # noqa: SLF001
        return False
    ok = dlg._ask_confirmation(  # noqa: SLF001
        "Disconnect Live Stream",
        f"The adapter is currently in use ({reason}).\n\n"
        "Disconnect the live telemetry stream so DTC Manager can query the vehicle?",
    )
    if not ok:
        dlg._set_status("Operation cancelled while live telemetry stream is active.")  # noqa: SLF001
        return False
    prev_key = dlg._current_selection_key()  # noqa: SLF001
    try:
        dlg._on_disconnect_live_bus()  # noqa: SLF001
    except Exception as exc:  # noqa: BLE001
        dlg._set_status(f"Could not disconnect live stream: {exc}")  # noqa: SLF001
        return False
    with QSignalBlocker(dlg.session_combo):
        dlg._populate_sessions()  # noqa: SLF001
        dlg._restore_selection_key(prev_key)  # noqa: SLF001
    dlg._sync_controls()  # noqa: SLF001
    remaining = _live_conflict_reason(dlg)
    if remaining:
        dlg._set_status(f"Adapter is still busy ({remaining}).")  # noqa: SLF001
    return not remaining


def _emit_clear_ok(dlg: DtcManagerDialog, op_id: int, status: str) -> None:
    dlg._signals.clear_finished.emit(op_id, True, status, "", "", "")  # noqa: FBT003, SLF001


def _emit_clear_error(
    dlg: DtcManagerDialog, op_id: int, err: str, err_tip: str, err_kind: str = ""
) -> None:
    dlg._signals.clear_finished.emit(op_id, False, "", err, err_tip, err_kind)  # noqa: FBT003, SLF001


def _session_display_label(dlg: DtcManagerDialog, prov: DiagnosticsProvider) -> str:
    sid_fn = getattr(dlg.controller, "protocol_session_id_for", None)
    meta_fn = getattr(dlg.controller, "protocol_session_meta", None)
    sid = sid_fn(prov.session) if callable(sid_fn) else None
    meta = meta_fn(sid) if (sid is not None and callable(meta_fn)) else None
    name = str(getattr(meta, "display_name", "") or "").strip() if meta is not None else ""
    return name or prov.protocol_id


def _start_read_session(
    dlg: DtcManagerDialog,
    prov: DiagnosticsProvider,
    *,
    include_pending: bool,
    include_permanent: bool,
) -> None:
    if not _ensure_not_bus_exclusive(dlg):
        return
    label = _session_display_label(dlg, prov)
    sid = capture_session_id(dlg.controller, prov.session)

    def _run_sess(op_id: int, _cancel: threading.Event) -> Callable[[], None]:
        try:
            entries = run_with_borrowed_session(
                dlg.controller,
                prov.session,
                lambda _s: prov.read_dtcs(
                    include_pending=include_pending,
                    include_permanent=include_permanent,
                ),
                session_id=sid,
            )
            rows = [(label, prov.protocol_id, e) for e in entries]
            msg = (
                f"Read {len(entries)} DTC(s) from {label}."
                if entries
                else f"No DTCs stored in {label}."
            )
            return lambda: dlg._signals.read_finished.emit(op_id, rows, msg, "", "", "")  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001
            u_msg, tech = format_diagnostic_error(exc, action="Read DTCs")
            ek = dashboard_analytics.classify_diagnostic_error(exc)
            return lambda u=u_msg, t=tech, k=ek: dlg._signals.read_finished.emit(  # noqa: SLF001
                op_id, [], "", u, t, k
            )

    _start_target_worker(
        dlg,
        _run_sess,
        initial_status=f"Reading DTCs from {label}...",
    )


def _start_read_scan_all(
    dlg: DtcManagerDialog,
    *,
    include_pending: bool,
    include_permanent: bool,
) -> None:
    targets = dlg._compatible_targets_for_scan()  # noqa: SLF001
    if not targets:
        dlg._set_status("No compatible modules available to scan.")  # noqa: SLF001
        return
    if not dlg._ensure_bus_available():  # noqa: SLF001
        return
    adapter = dlg._adapter_snapshot()  # noqa: SLF001
    catalog = dlg._build_catalog()  # noqa: SLF001

    def _run_scan(op_id: int, cancel_ev: threading.Event) -> Callable[[], None]:
        try:
            payload = run_scan_all_targets_detailed(
                dlg,
                targets,
                adapter,
                catalog,
                include_pending=include_pending,
                include_permanent=include_permanent,
                cancel_event=cancel_ev,
                on_progress=lambda text: dlg._signals.progress.emit(op_id, text),  # noqa: SLF001
            )
            return lambda: dlg._signals.scan_all_finished.emit(op_id, payload, "", "", "")  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001
            u_msg, tech = format_diagnostic_error(exc, action="Module scan")
            ek = dashboard_analytics.classify_diagnostic_error(exc)
            return lambda u=u_msg, t=tech, k=ek: dlg._signals.scan_all_finished.emit(  # noqa: SLF001
                op_id, None, u, t, k
            )

    _start_target_worker(
        dlg,
        _run_scan,
        cancellable=True,
        cancel_target="read",
        initial_status=f"Scanning 1/{len(targets)}: {targets[0].name}...",
    )


def on_read_clicked(dlg: DtcManagerDialog) -> None:
    if dlg._worker_busy:  # noqa: SLF001
        if dlg._worker_cancellable and dlg._worker_cancel_target == "read":  # noqa: SLF001
            dlg._cancel_event.set()  # noqa: SLF001
            dlg.read_btn.setEnabled(False)
            dlg._set_status("Cancelling scan...")  # noqa: SLF001
        return
    include_pending = dlg.pending_cb.isChecked()
    include_permanent = dlg.permanent_cb.isChecked()

    prov = dlg._provider()  # noqa: SLF001
    if prov is not None:
        _start_read_session(
            dlg,
            prov,
            include_pending=include_pending,
            include_permanent=include_permanent,
        )
        return
    if dlg.is_scan_all_selected():
        _start_read_scan_all(
            dlg,
            include_pending=include_pending,
            include_permanent=include_permanent,
        )
        return

    tgt = dlg.current_target()
    if tgt is None:
        dlg._set_status("No active diagnostic session or module selected.")  # noqa: SLF001
        return
    if not dlg._ensure_bus_available():  # noqa: SLF001
        return
    adapter = dlg._adapter_snapshot()  # noqa: SLF001
    catalog = dlg._build_catalog()  # noqa: SLF001

    def _run_tgt(op_id: int, _cancel: threading.Event) -> Callable[[], None]:
        try:
            rows, msg = dlg._run_read_single_target(  # noqa: SLF001
                tgt,
                adapter,
                catalog,
                include_pending=include_pending,
                include_permanent=include_permanent,
            )
            return lambda: dlg._signals.read_finished.emit(op_id, rows, msg, "", "", "")  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001
            u_msg, tech = format_diagnostic_error(exc, action="Read DTCs", target_name=tgt.name)
            ek = dashboard_analytics.classify_diagnostic_error(exc)
            return lambda u=u_msg, t=tech, k=ek: dlg._signals.read_finished.emit(  # noqa: SLF001
                op_id, [], "", u, t, k
            )

    _start_target_worker(dlg, _run_tgt, initial_status=f"Reading DTCs from {tgt.name}...")


def on_freeze_clicked(dlg: DtcManagerDialog) -> None:
    if dlg._worker_busy:  # noqa: SLF001
        return
    selected = dlg._selected_dtc_entry()  # noqa: SLF001

    prov = dlg._provider()  # noqa: SLF001
    if prov is not None:
        if not _ensure_not_bus_exclusive(dlg):
            return
        active_prov = prov
        sid = capture_session_id(dlg.controller, active_prov.session)

        def _run_sess_ff(op_id: int, _cancel: threading.Event) -> Callable[[], None]:
            try:
                snap = run_with_borrowed_session(
                    dlg.controller,
                    active_prov.session,
                    lambda _s: active_prov.read_freeze_frame(dtc_entry=selected),
                    session_id=sid,
                )
                return lambda: dlg._signals.freeze_finished.emit(op_id, snap, "", "")  # noqa: SLF001
            except Exception as exc:  # noqa: BLE001
                u_msg, tech = format_diagnostic_error(exc, action="Read Freeze Frame")
                return lambda u=u_msg, t=tech: dlg._signals.freeze_finished.emit(op_id, None, u, t)  # noqa: SLF001

        _start_target_worker(dlg, _run_sess_ff, initial_status="Reading Freeze Frame...")
        return

    tgt = dlg.current_target()
    if tgt is None:
        dlg._set_status("Select a specific module to read Freeze Frame.")  # noqa: SLF001
        return
    if not dlg._ensure_bus_available():  # noqa: SLF001
        return
    adapter = dlg._adapter_snapshot()  # noqa: SLF001
    catalog = dlg._build_catalog()  # noqa: SLF001

    def _run_tgt_ff(op_id: int, _cancel: threading.Event) -> Callable[[], None]:
        try:
            snap = dlg._run_on_target(  # noqa: SLF001
                tgt,
                adapter,
                catalog,
                lambda dprov: dprov.read_freeze_frame(dtc_entry=selected),
            )
            return lambda: dlg._signals.freeze_finished.emit(op_id, snap, "", "")  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001
            u_msg, tech = format_diagnostic_error(
                exc, action="Read Freeze Frame", target_name=tgt.name
            )
            return lambda u=u_msg, t=tech: dlg._signals.freeze_finished.emit(op_id, None, u, t)  # noqa: SLF001

    _start_target_worker(dlg, _run_tgt_ff, initial_status=f"Reading Freeze Frame ({tgt.name})...")


def _start_clear_session(dlg: DtcManagerDialog, prov: DiagnosticsProvider) -> None:
    if not _ensure_not_bus_exclusive(dlg):
        return
    if not dlg._confirm_clear_prompt(f"ECU ({prov.protocol_id})"):  # noqa: SLF001
        return
    if not _ensure_not_bus_exclusive(dlg):
        return
    sid = capture_session_id(dlg.controller, prov.session)

    def _run_sess_clr(op_id: int, _cancel: threading.Event) -> Callable[[], None]:
        try:
            run_with_borrowed_session(
                dlg.controller,
                prov.session,
                lambda _s: prov.clear_dtcs(confirmed=True),
                mutating=True,
                session_id=sid,
            )
            msg = f"DTCs cleared via {prov.protocol_id}."
            return lambda: _emit_clear_ok(dlg, op_id, msg)
        except Exception as exc:  # noqa: BLE001
            u_msg, tech = format_diagnostic_error(exc, action="Clear DTCs")
            ek = dashboard_analytics.classify_diagnostic_error(exc)
            return lambda u=u_msg, t=tech, k=ek: _emit_clear_error(dlg, op_id, u, t, k)

    _start_target_worker(
        dlg, _run_sess_clr, initial_status=f"Clearing DTCs ({prov.protocol_id})..."
    )


def _resolve_clear_target(dlg: DtcManagerDialog) -> DiagnosticTargetSpec | None:
    tgt = dlg.current_target()
    if tgt is None:
        dlg._set_status("Select a specific module to clear DTCs.")  # noqa: SLF001
        return None
    if not tgt.supports_clear:
        dlg._set_status(f"{tgt.name} does not support clearing DTCs.")  # noqa: SLF001
        return None
    if not dlg._confirm_clear_prompt(tgt.name) or not dlg._ensure_bus_available():  # noqa: SLF001
        return None
    return tgt


def _resolve_clear_all_targets(
    dlg: DtcManagerDialog,
) -> tuple[list[DiagnosticTargetSpec], list[DiagnosticTargetSpec]] | None:
    compat = dlg._compatible_targets_for_scan()  # noqa: SLF001
    clearable = [t for t in compat if t.supports_clear]
    unsupported = [t for t in compat if not t.supports_clear]
    if not clearable:
        dlg._set_status("No compatible modules support clearing DTCs.")  # noqa: SLF001
        return None
    selected = dlg._prompt_clear_all_targets(clearable, unsupported)  # noqa: SLF001
    if selected is None or not selected:
        dlg._set_status("Clear DTCs cancelled by operator.")  # noqa: SLF001
        return None
    if not dlg._ensure_bus_available():  # noqa: SLF001
        return None
    return selected, compat


def _start_clear_all(dlg: DtcManagerDialog) -> None:
    resolved = _resolve_clear_all_targets(dlg)
    if resolved is None:
        return
    selected, compat = resolved
    adapter = dlg._adapter_snapshot()  # noqa: SLF001
    catalog = dlg._build_catalog()  # noqa: SLF001
    dlg._hide_clear_summary()  # noqa: SLF001

    def _run_clr_all(op_id: int, cancel_ev: threading.Event) -> Callable[[], None]:
        try:
            report = run_clear_all_targets(
                dlg,
                selected,
                adapter,
                catalog,
                all_targets=compat,
                cancel_event=cancel_ev,
                on_progress=lambda text: dlg._signals.progress.emit(op_id, text),  # noqa: SLF001
            )
            return lambda: dlg._signals.clear_all_finished.emit(op_id, report, "", "", "")  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001
            u_msg, tech = format_diagnostic_error(exc, action="Clear DTCs")
            ek = dashboard_analytics.classify_diagnostic_error(exc)
            return lambda u=u_msg, t=tech, k=ek: dlg._signals.clear_all_finished.emit(  # noqa: SLF001
                op_id, None, u, t, k
            )

    _start_target_worker(
        dlg,
        _run_clr_all,
        cancellable=True,
        cancel_target="clear",
        initial_status=f"Clearing 1/{len(selected)}: {selected[0].name}...",
    )


def on_clear_clicked(dlg: DtcManagerDialog) -> None:
    if dlg._worker_busy:  # noqa: SLF001
        if dlg._worker_cancellable and dlg._worker_cancel_target == "clear":  # noqa: SLF001
            dlg._cancel_event.set()  # noqa: SLF001
            dlg.clear_btn.setEnabled(False)
            dlg._set_status("Cancelling clear...")  # noqa: SLF001
        return
    prov = dlg._provider()  # noqa: SLF001
    if prov is not None:
        _start_clear_session(dlg, prov)
        return
    if dlg.is_scan_all_selected():
        _start_clear_all(dlg)
        return
    tgt = _resolve_clear_target(dlg)
    if tgt is None:
        return
    adapter = dlg._adapter_snapshot()  # noqa: SLF001
    catalog = dlg._build_catalog()  # noqa: SLF001

    def _run_tgt_clr(op_id: int, _cancel: threading.Event) -> Callable[[], None]:
        try:
            dlg._run_on_target(  # noqa: SLF001
                tgt, adapter, catalog, lambda dprov: dprov.clear_dtcs(confirmed=True)
            )
            msg = f"DTCs cleared on {tgt.name}."
            return lambda: _emit_clear_ok(dlg, op_id, msg)
        except Exception as exc:  # noqa: BLE001
            u_msg, tech = format_diagnostic_error(exc, action="Clear DTCs", target_name=tgt.name)
            ek = dashboard_analytics.classify_diagnostic_error(exc)
            return lambda u=u_msg, t=tech, k=ek: _emit_clear_error(dlg, op_id, u, t, k)

    _start_target_worker(dlg, _run_tgt_clr, initial_status=f"Clearing DTCs on {tgt.name}...")


def _read_dtcs_sync_session(
    dlg: DtcManagerDialog,
    prov: DiagnosticsProvider,
    *,
    include_pending: bool,
    include_permanent: bool,
) -> list[DtcEntry]:
    if not _ensure_not_bus_exclusive(dlg):
        return []
    try:
        with dlg._busy(), bus_exclusive_lease(dlg.controller, "dtc_manager"):  # noqa: SLF001
            entries = run_with_borrowed_session(
                dlg.controller,
                prov.session,
                lambda _s: prov.read_dtcs(
                    include_pending=include_pending,
                    include_permanent=include_permanent,
                ),
            )
    except Exception as exc:  # noqa: BLE001
        u_msg, tech = format_diagnostic_error(exc, action="Read DTCs")
        dlg._set_status(u_msg, tech)  # noqa: SLF001
        return []
    label = _session_display_label(dlg, prov)
    msg = f"Read {len(entries)} DTC(s) from {label}." if entries else f"No DTCs stored in {label}."
    dlg._apply_read_result([(label, prov.protocol_id, e) for e in entries], msg)  # noqa: SLF001
    return list(entries)


def _read_dtcs_sync_target(
    dlg: DtcManagerDialog,
    tgt: DiagnosticTargetSpec,
    *,
    include_pending: bool,
    include_permanent: bool,
) -> list[DtcEntry]:
    if not dlg._ensure_bus_available():  # noqa: SLF001
        return []
    adapter = dlg._adapter_snapshot()  # noqa: SLF001
    catalog = dlg._build_catalog()  # noqa: SLF001
    try:
        with dlg._busy():  # noqa: SLF001
            rows, msg = dlg._run_read_single_target(  # noqa: SLF001
                tgt,
                adapter,
                catalog,
                include_pending=include_pending,
                include_permanent=include_permanent,
            )
    except Exception as exc:  # noqa: BLE001
        u_msg, tech = format_diagnostic_error(exc, action="Read DTCs", target_name=tgt.name)
        dlg._set_status(u_msg, tech)  # noqa: SLF001
        return []
    dlg._apply_read_result(rows, msg)  # noqa: SLF001
    return [entry for _mod, _pid, entry in rows]


def scan_all_targets_sync(dlg: DtcManagerDialog) -> list[DtcEntry]:
    targets = dlg._compatible_targets_for_scan()  # noqa: SLF001
    if not targets:
        dlg._set_status("No compatible modules available to scan.")  # noqa: SLF001
        return []
    if not dlg._ensure_bus_available():  # noqa: SLF001
        return []
    adapter = dlg._adapter_snapshot()  # noqa: SLF001
    catalog = dlg._build_catalog()  # noqa: SLF001
    try:
        with dlg._busy():  # noqa: SLF001
            payload = run_scan_all_targets_detailed(
                dlg,
                targets,
                adapter,
                catalog,
                include_pending=dlg.pending_cb.isChecked(),
                include_permanent=dlg.permanent_cb.isChecked(),
            )
    except Exception as exc:  # noqa: BLE001
        u_msg, tech = format_diagnostic_error(exc, action="Module scan")
        dlg._set_status(u_msg, tech)  # noqa: SLF001
        return []
    dlg._apply_read_result(  # noqa: SLF001
        payload.rows,
        payload.status,
        row_target_ids=payload.row_target_ids,
        scan_summaries=payload.summaries,
    )
    return [entry for _mod, _pid, entry in payload.rows]


def read_dtcs_sync(dlg: DtcManagerDialog) -> list[DtcEntry]:
    if dlg._worker_busy:  # noqa: SLF001
        return []
    include_pending = dlg.pending_cb.isChecked()
    include_permanent = dlg.permanent_cb.isChecked()
    prov = dlg._provider()  # noqa: SLF001
    if prov is not None:
        return _read_dtcs_sync_session(
            dlg,
            prov,
            include_pending=include_pending,
            include_permanent=include_permanent,
        )
    if dlg.is_scan_all_selected():
        return dlg._scan_all_targets()  # noqa: SLF001

    tgt = dlg.current_target()
    if tgt is None:
        dlg._set_status("No active diagnostic session or module selected.")  # noqa: SLF001
        return []
    return _read_dtcs_sync_target(
        dlg,
        tgt,
        include_pending=include_pending,
        include_permanent=include_permanent,
    )


def _read_freeze_frame_sync_session(
    dlg: DtcManagerDialog,
    prov: DiagnosticsProvider,
    selected: DtcEntry | None,
) -> None:
    if not _ensure_not_bus_exclusive(dlg):
        return
    try:
        with dlg._busy(), bus_exclusive_lease(dlg.controller, "dtc_manager"):  # noqa: SLF001
            snap = run_with_borrowed_session(
                dlg.controller,
                prov.session,
                lambda _s: prov.read_freeze_frame(dtc_entry=selected),
            )
    except Exception as exc:  # noqa: BLE001
        u_msg, tech = format_diagnostic_error(exc, action="Read Freeze Frame")
        dlg._set_status(u_msg, tech)  # noqa: SLF001
        return
    dlg._render_freeze_frame(snap)  # noqa: SLF001


def read_freeze_frame_sync(dlg: DtcManagerDialog) -> None:
    if dlg._worker_busy:  # noqa: SLF001
        return
    selected = dlg._selected_dtc_entry()  # noqa: SLF001

    prov = dlg._provider()  # noqa: SLF001
    if prov is not None:
        _read_freeze_frame_sync_session(dlg, prov, selected)
        return

    tgt = dlg.current_target()
    if tgt is None:
        dlg._set_status("Select a specific module to read Freeze Frame.")  # noqa: SLF001
        return
    if not dlg._ensure_bus_available():  # noqa: SLF001
        return
    adapter = dlg._adapter_snapshot()  # noqa: SLF001
    catalog = dlg._build_catalog()  # noqa: SLF001
    try:
        with dlg._busy():  # noqa: SLF001
            snap = dlg._run_on_target(  # noqa: SLF001
                tgt,
                adapter,
                catalog,
                lambda dprov: dprov.read_freeze_frame(dtc_entry=selected),
            )
    except Exception as exc:  # noqa: BLE001
        u_msg, tech = format_diagnostic_error(exc, action="Read Freeze Frame", target_name=tgt.name)
        dlg._set_status(u_msg, tech)  # noqa: SLF001
        return
    dlg._render_freeze_frame(snap)  # noqa: SLF001


def _clear_dtcs_sync_session(dlg: DtcManagerDialog, prov: DiagnosticsProvider) -> bool:
    if not _ensure_not_bus_exclusive(dlg):
        return False
    if not dlg._confirm_clear_prompt(f"ECU ({prov.protocol_id})"):  # noqa: SLF001
        return False
    if not _ensure_not_bus_exclusive(dlg):
        return False
    try:
        with dlg._busy(), bus_exclusive_lease(dlg.controller, "dtc_manager"):  # noqa: SLF001
            run_with_borrowed_session(
                dlg.controller,
                prov.session,
                lambda _s: prov.clear_dtcs(confirmed=True),
                mutating=True,
            )
    except Exception as exc:  # noqa: BLE001
        u_msg, tech = format_diagnostic_error(exc, action="Clear DTCs")
        dlg._set_status(u_msg, tech)  # noqa: SLF001
        return False
    dlg._apply_clear_result(f"DTCs cleared via {prov.protocol_id}.")  # noqa: SLF001
    return True


def _clear_dtcs_sync_all(dlg: DtcManagerDialog) -> bool:
    resolved = _resolve_clear_all_targets(dlg)
    if resolved is None:
        return False
    selected, compat = resolved
    adapter = dlg._adapter_snapshot()  # noqa: SLF001
    catalog = dlg._build_catalog()  # noqa: SLF001
    dlg._hide_clear_summary()  # noqa: SLF001
    try:
        with dlg._busy():  # noqa: SLF001
            report = run_clear_all_targets(
                dlg,
                selected,
                adapter,
                catalog,
                all_targets=compat,
            )
    except Exception as exc:  # noqa: BLE001
        u_msg, tech = format_diagnostic_error(exc, action="Clear DTCs")
        dlg._set_status(u_msg, tech)  # noqa: SLF001
        return False
    dlg._apply_clear_all_result(report)  # noqa: SLF001
    return report.succeeded_fully


def clear_dtcs_sync(dlg: DtcManagerDialog) -> bool:
    if dlg._worker_busy:  # noqa: SLF001
        return False
    prov = dlg._provider()  # noqa: SLF001
    if prov is not None:
        return _clear_dtcs_sync_session(dlg, prov)
    if dlg.is_scan_all_selected():
        return _clear_dtcs_sync_all(dlg)
    tgt = _resolve_clear_target(dlg)
    if tgt is None:
        return False
    adapter = dlg._adapter_snapshot()  # noqa: SLF001
    catalog = dlg._build_catalog()  # noqa: SLF001
    try:
        with dlg._busy():  # noqa: SLF001
            dlg._run_on_target(  # noqa: SLF001
                tgt, adapter, catalog, lambda dprov: dprov.clear_dtcs(confirmed=True)
            )
    except Exception as exc:  # noqa: BLE001
        u_msg, tech = format_diagnostic_error(exc, action="Clear DTCs", target_name=tgt.name)
        dlg._set_status(u_msg, tech)  # noqa: SLF001
        return False
    dlg._apply_clear_result(f"DTCs cleared on {tgt.name}.")  # noqa: SLF001
    return True
