"""Async worker and synchronous read/freeze/clear operations for DtcManagerDialog."""

from __future__ import annotations

from typing import TYPE_CHECKING

from nulz.diagnostics import (
    DiagnosticsProvider,
    DiagnosticTargetSpec,
    format_diagnostic_error,
)
from nulz.qt_ui.dialogs._ecu_tools_ops import capture_session_id, run_with_borrowed_session

if TYPE_CHECKING:
    import threading

    from nulz.protocols.base import DtcEntry
    from nulz.qt_ui.dialogs.dtc_manager_dialog import DtcManagerDialog


def _emit_clear_ok(dlg: DtcManagerDialog, op_id: int, status: str) -> None:
    dlg._signals.clear_finished.emit(op_id, True, status, "", "")  # noqa: FBT003, SLF001


def _emit_clear_error(dlg: DtcManagerDialog, op_id: int, err: str, err_tip: str) -> None:
    dlg._signals.clear_finished.emit(op_id, False, "", err, err_tip)  # noqa: FBT003, SLF001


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
    label = _session_display_label(dlg, prov)
    sid = capture_session_id(dlg.controller, prov.session)

    def _run_sess(op_id: int, _cancel: threading.Event) -> None:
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
            dlg._signals.read_finished.emit(op_id, rows, msg, "", "")  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001
            u_msg, tech = format_diagnostic_error(exc, action="Read DTCs")
            dlg._signals.read_finished.emit(op_id, [], "", u_msg, tech)  # noqa: SLF001

    dlg._start_worker(  # noqa: SLF001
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

    def _run_scan(op_id: int, cancel_ev: threading.Event) -> None:
        try:
            rows, msg = dlg._run_scan_all_targets(  # noqa: SLF001
                targets,
                adapter,
                catalog,
                include_pending=include_pending,
                include_permanent=include_permanent,
                cancel_event=cancel_ev,
                on_progress=lambda text: dlg._signals.progress.emit(op_id, text),  # noqa: SLF001
            )
            dlg._signals.read_finished.emit(op_id, rows, msg, "", "")  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001
            u_msg, tech = format_diagnostic_error(exc, action="Module scan")
            dlg._signals.read_finished.emit(op_id, [], "", u_msg, tech)  # noqa: SLF001

    dlg._start_worker(  # noqa: SLF001
        _run_scan,
        cancellable=True,
        initial_status=f"Scanning 1/{len(targets)}: {targets[0].name}...",
    )


def on_read_clicked(dlg: DtcManagerDialog) -> None:
    if dlg._worker_busy:  # noqa: SLF001
        if dlg._worker_cancellable:  # noqa: SLF001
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

    def _run_tgt(op_id: int, _cancel: threading.Event) -> None:
        try:
            rows, msg = dlg._run_read_single_target(  # noqa: SLF001
                tgt,
                adapter,
                catalog,
                include_pending=include_pending,
                include_permanent=include_permanent,
            )
            dlg._signals.read_finished.emit(op_id, rows, msg, "", "")  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001
            u_msg, tech = format_diagnostic_error(exc, action="Read DTCs", target_name=tgt.name)
            dlg._signals.read_finished.emit(op_id, [], "", u_msg, tech)  # noqa: SLF001

    dlg._start_worker(_run_tgt, initial_status=f"Reading DTCs from {tgt.name}...")  # noqa: SLF001


def on_freeze_clicked(dlg: DtcManagerDialog) -> None:
    if dlg._worker_busy:  # noqa: SLF001
        return
    selected = dlg._selected_dtc_entry()  # noqa: SLF001

    prov = dlg._provider()  # noqa: SLF001
    if prov is not None:
        active_prov = prov
        sid = capture_session_id(dlg.controller, active_prov.session)

        def _run_sess_ff(op_id: int, _cancel: threading.Event) -> None:
            try:
                snap = run_with_borrowed_session(
                    dlg.controller,
                    active_prov.session,
                    lambda _s: active_prov.read_freeze_frame(dtc_entry=selected),
                    session_id=sid,
                )
                dlg._signals.freeze_finished.emit(op_id, snap, "", "")  # noqa: SLF001
            except Exception as exc:  # noqa: BLE001
                u_msg, tech = format_diagnostic_error(exc, action="Read Freeze Frame")
                dlg._signals.freeze_finished.emit(op_id, None, u_msg, tech)  # noqa: SLF001

        dlg._start_worker(_run_sess_ff, initial_status="Reading Freeze Frame...")  # noqa: SLF001
        return

    tgt = dlg.current_target()
    if tgt is None:
        dlg._set_status("Select a specific module to read Freeze Frame.")  # noqa: SLF001
        return
    if not dlg._ensure_bus_available():  # noqa: SLF001
        return
    adapter = dlg._adapter_snapshot()  # noqa: SLF001
    catalog = dlg._build_catalog()  # noqa: SLF001

    def _run_tgt_ff(op_id: int, _cancel: threading.Event) -> None:
        try:
            snap = dlg._run_on_target(  # noqa: SLF001
                tgt,
                adapter,
                catalog,
                lambda dprov: dprov.read_freeze_frame(dtc_entry=selected),
            )
            dlg._signals.freeze_finished.emit(op_id, snap, "", "")  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001
            u_msg, tech = format_diagnostic_error(
                exc, action="Read Freeze Frame", target_name=tgt.name
            )
            dlg._signals.freeze_finished.emit(op_id, None, u_msg, tech)  # noqa: SLF001

    dlg._start_worker(_run_tgt_ff, initial_status=f"Reading Freeze Frame ({tgt.name})...")  # noqa: SLF001


def _start_clear_session(dlg: DtcManagerDialog, prov: DiagnosticsProvider) -> None:
    if not dlg._confirm_clear_prompt(f"ECU ({prov.protocol_id})"):  # noqa: SLF001
        return
    sid = capture_session_id(dlg.controller, prov.session)

    def _run_sess_clr(op_id: int, _cancel: threading.Event) -> None:
        try:
            run_with_borrowed_session(
                dlg.controller,
                prov.session,
                lambda _s: prov.clear_dtcs(confirmed=True),
                mutating=True,
                session_id=sid,
            )
            _emit_clear_ok(dlg, op_id, f"DTCs cleared via {prov.protocol_id}.")
        except Exception as exc:  # noqa: BLE001
            u_msg, tech = format_diagnostic_error(exc, action="Clear DTCs")
            _emit_clear_error(dlg, op_id, u_msg, tech)

    dlg._start_worker(_run_sess_clr, initial_status=f"Clearing DTCs ({prov.protocol_id})...")  # noqa: SLF001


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


def on_clear_clicked(dlg: DtcManagerDialog) -> None:
    if dlg._worker_busy:  # noqa: SLF001
        return
    prov = dlg._provider()  # noqa: SLF001
    if prov is not None:
        _start_clear_session(dlg, prov)
        return
    tgt = _resolve_clear_target(dlg)
    if tgt is None:
        return
    adapter = dlg._adapter_snapshot()  # noqa: SLF001
    catalog = dlg._build_catalog()  # noqa: SLF001

    def _run_tgt_clr(op_id: int, _cancel: threading.Event) -> None:
        try:
            dlg._run_on_target(  # noqa: SLF001
                tgt, adapter, catalog, lambda dprov: dprov.clear_dtcs(confirmed=True)
            )
            _emit_clear_ok(dlg, op_id, f"DTCs cleared on {tgt.name}.")
        except Exception as exc:  # noqa: BLE001
            u_msg, tech = format_diagnostic_error(exc, action="Clear DTCs", target_name=tgt.name)
            _emit_clear_error(dlg, op_id, u_msg, tech)

    dlg._start_worker(_run_tgt_clr, initial_status=f"Clearing DTCs on {tgt.name}...")  # noqa: SLF001


def _read_dtcs_sync_session(
    dlg: DtcManagerDialog,
    prov: DiagnosticsProvider,
    *,
    include_pending: bool,
    include_permanent: bool,
) -> list[DtcEntry]:
    try:
        with dlg._busy():  # noqa: SLF001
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


def read_freeze_frame_sync(dlg: DtcManagerDialog) -> None:
    if dlg._worker_busy:  # noqa: SLF001
        return
    selected = dlg._selected_dtc_entry()  # noqa: SLF001

    prov = dlg._provider()  # noqa: SLF001
    if prov is not None:
        try:
            with dlg._busy():  # noqa: SLF001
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
    if not dlg._confirm_clear_prompt(f"ECU ({prov.protocol_id})"):  # noqa: SLF001
        return False
    try:
        with dlg._busy():  # noqa: SLF001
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


def clear_dtcs_sync(dlg: DtcManagerDialog) -> bool:
    if dlg._worker_busy:  # noqa: SLF001
        return False
    prov = dlg._provider()  # noqa: SLF001
    if prov is not None:
        return _clear_dtcs_sync_session(dlg, prov)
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
