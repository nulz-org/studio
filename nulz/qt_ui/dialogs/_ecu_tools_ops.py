"""On-demand transport execution, cooperative borrow, and async workers for EcuToolsDialog."""

from __future__ import annotations

import contextlib
import itertools
from typing import TYPE_CHECKING, TypeVar

from PySide6.QtCore import QObject, QSignalBlocker, Signal

from nulz import analytics as dashboard_analytics
from nulz.diagnostics import (
    DiagnosticTargetSpec,
    EcuToolsProvider,
    LearningTableSnapshot,
    format_diagnostic_error,
)
from nulz.protocols.ssm import SsmSession
from nulz.qt_ui.dialogs._dtc_dialog_transport import (
    acquire_bus_lease,
    bus_exclusive_lease,
    create_target_session,
    open_target_connection,
    release_bus_lease,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from nulz.protocols.base import EcuInfo, ProtocolSession
    from nulz.qt_ui.dialogs._dtc_dialog_ui import _AdapterSnapshot
    from nulz.qt_ui.dialogs.ecu_tools_dialog import EcuToolsDialog

_T = TypeVar("_T")
_ECU_TOOLS_LEASE_SEQ = itertools.count(1)


class _EcuToolsWorkerSignals(QObject):
    info_finished = Signal(int, object, str, str, str, str)
    probe_finished = Signal(int, object, str, str, str, str)
    ltv_finished = Signal(int, object, str, str, str, str)
    reset_finished = Signal(int, bool, str, str, str, str)


def capture_session_id(controller: object, session: ProtocolSession) -> str | None:
    """Resolve ``session``'s registered ID on ``controller`` on the caller thread."""
    sid_fn = getattr(controller, "protocol_session_id_for", None)
    if not callable(sid_fn):
        return None
    raw = sid_fn(session)
    return raw if isinstance(raw, str) and raw else None


def run_with_borrowed_session(
    controller: object,
    session: ProtocolSession,
    fn: Callable[[ProtocolSession], _T],
    *,
    mutating: bool = False,
    session_id: str | None = None,
) -> _T:
    """Borrow ``session`` cooperatively when registered on ``controller``, else run directly."""
    borrow_fn = getattr(controller, "borrow_protocol_session", None)
    sid = session_id if session_id is not None else capture_session_id(controller, session)
    if sid is not None and callable(borrow_fn):
        with borrow_fn(sid, mutating=mutating) as borrowed:
            return fn(borrowed)
    return fn(session)


def run_ecu_tools_on_target(
    dlg: EcuToolsDialog,
    target: DiagnosticTargetSpec,
    adapter: _AdapterSnapshot,
    fn: Callable[[EcuToolsProvider], _T],
) -> _T:
    """Open an on-demand transport connection for ``target`` and run ``fn`` on its provider."""
    owner = f"ecu_tools:{next(_ECU_TOOLS_LEASE_SEQ)}"
    acquire_fn = getattr(dlg.controller, "acquire_bus_exclusive", None)
    release_fn = getattr(dlg.controller, "release_bus_exclusive", None)
    lease_held = False
    if callable(acquire_fn):
        acquire_fn(owner)
        lease_held = True
    try:
        close_ext = getattr(dlg.controller, "close_external_bus_sessions", None)
        if callable(close_ext) and not close_ext(wait_timeout_s=2.0):
            raise RuntimeError(
                "Active raw bus (K-Line) I/O did not stop within timeout; "
                "adapter may still be busy."
            )
        conn, owns = open_target_connection(dlg, target, adapter)
        try:
            sess = create_target_session(dlg, target, conn)
            if isinstance(sess, SsmSession) and sess.logger_def is None:
                logger_def = getattr(dlg.controller, "logger_xml_definition", None)
                if logger_def is not None:
                    sess.set_logger_def(logger_def)
            with sess:
                return fn(EcuToolsProvider(sess))
        finally:
            if owns:
                with contextlib.suppress(Exception):
                    conn.close()
    finally:
        if lease_held and callable(release_fn):
            with contextlib.suppress(Exception):
                release_fn(owner)


def format_ecu_info_clipboard(
    *,
    vin: str,
    cal: str,
    ecu_id: str,
    part_number: str,
    extra_rows: Mapping[str, str],
) -> str:
    lines = [
        f"VIN: {vin}",
        f"Calibration ID / CVN: {cal}",
        f"ECU ID: {ecu_id}",
        f"Part Number: {part_number}",
    ]
    for k, v in extra_rows.items():
        lines.append(f"{k}: {v}")
    return "\n".join(lines)


def emit_ecu_reset_lifecycle(controller: object) -> None:
    emit_fn = getattr(controller, "emit_bus_lifecycle", None)
    if callable(emit_fn):
        with contextlib.suppress(Exception):
            emit_fn("ecu_reset")


def _ecu_live_conflict_reason(dlg: EcuToolsDialog) -> str:
    return (
        (dlg._live_bus_conflict_provider() or "").strip()  # noqa: SLF001
        if callable(dlg._live_bus_conflict_provider)  # noqa: SLF001
        else ""
    )


def _ensure_ecu_not_bus_exclusive(dlg: EcuToolsDialog) -> bool:
    if bool(getattr(dlg.controller, "bus_exclusive_active", False)):
        reason = _ecu_live_conflict_reason(dlg)
        detail = f" ({reason})" if reason else ""
        dlg._set_status(  # noqa: SLF001
            f"Adapter is busy with an exclusive bus operation{detail}. Wait for it to finish first."
        )
        return False
    return True


def ensure_ecu_tools_bus_available(dlg: EcuToolsDialog) -> bool:
    if not _ensure_ecu_not_bus_exclusive(dlg):
        return False
    reason = _ecu_live_conflict_reason(dlg)
    if not reason:
        return True
    if not callable(dlg._on_disconnect_live_bus):  # noqa: SLF001
        dlg._set_status(f"Adapter is busy ({reason}). Stop live capture first.")  # noqa: SLF001
        return False
    ok = dlg._ask_confirmation(  # noqa: SLF001
        "Disconnect Live Stream",
        f"The adapter is currently in use ({reason}).\n\n"
        "Disconnect the live telemetry stream so ECU Tools can query the vehicle?",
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
    remaining = _ecu_live_conflict_reason(dlg)
    if remaining:
        dlg._set_status(f"Adapter is still busy ({remaining}).")  # noqa: SLF001
    return not remaining


def _start_target_worker(
    dlg: EcuToolsDialog,
    fn: Callable[[int], Callable[[], None]],
    *,
    initial_status: str = "",
) -> None:
    if dlg._worker_busy:  # noqa: SLF001
        return
    owner = acquire_bus_lease(dlg.controller, "ecu_tools:worker")
    worker_entered = False

    def _wrapped(op_id: int) -> None:
        nonlocal worker_entered
        worker_entered = True
        try:
            emit_fn = fn(op_id)
        finally:
            release_bus_lease(dlg.controller, owner)
        emit_fn()

    try:
        dlg._start_worker(_wrapped, initial_status=initial_status)  # noqa: SLF001
    except Exception:
        if not worker_entered:
            release_bus_lease(dlg.controller, owner)
        raise


def start_read_info_worker(dlg: EcuToolsDialog) -> None:
    sess = dlg.current_session()
    if sess is not None:
        if not _ensure_ecu_not_bus_exclusive(dlg):
            return
        sid = capture_session_id(dlg.controller, sess)

        def _run_sess(op_id: int) -> Callable[[], None]:
            try:
                info = run_with_borrowed_session(
                    dlg.controller,
                    sess,
                    lambda s: EcuToolsProvider(s).read_ecu_info(),
                    session_id=sid,
                )
                msg = f"ECU identification loaded ({info.protocol_id})."
                return lambda: dlg._signals.info_finished.emit(op_id, info, msg, "", "", "")  # noqa: SLF001
            except Exception as exc:  # noqa: BLE001
                u_msg, tech = format_diagnostic_error(exc, action="Read ECU Info")
                ek = dashboard_analytics.classify_diagnostic_error(exc)
                return lambda u=u_msg, t=tech, k=ek: dlg._signals.info_finished.emit(  # noqa: SLF001
                    op_id, None, "", u, t, k
                )

        _start_target_worker(
            dlg, _run_sess, initial_status=f"Reading ECU Info ({sess.protocol_id})..."
        )
        return

    tgt = dlg.current_target()
    if tgt is None:
        dlg._set_status("Select an active session or module to read ECU info.")  # noqa: SLF001
        return
    if not dlg._ensure_bus_available():  # noqa: SLF001
        return
    adapter = dlg._adapter_snapshot()  # noqa: SLF001

    def _run_tgt(op_id: int) -> Callable[[], None]:
        try:
            info = run_ecu_tools_on_target(dlg, tgt, adapter, lambda p: p.read_ecu_info())
            msg = f"ECU identification loaded ({tgt.name})."
            return lambda: dlg._signals.info_finished.emit(op_id, info, msg, "", "", "")  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001
            u_msg, tech = format_diagnostic_error(exc, action="Read ECU Info", target_name=tgt.name)
            ek = dashboard_analytics.classify_diagnostic_error(exc)
            return lambda u=u_msg, t=tech, k=ek: dlg._signals.info_finished.emit(  # noqa: SLF001
                op_id, None, "", u, t, k
            )

    _start_target_worker(dlg, _run_tgt, initial_status=f"Reading ECU Info from {tgt.name}...")


def start_probe_capabilities_worker(dlg: EcuToolsDialog) -> None:
    sess = dlg.current_session()
    if sess is not None:
        if not _ensure_ecu_not_bus_exclusive(dlg):
            return
        sid = capture_session_id(dlg.controller, sess)

        def _run_sess(op_id: int) -> Callable[[], None]:
            try:
                caps = run_with_borrowed_session(
                    dlg.controller,
                    sess,
                    lambda s: EcuToolsProvider(s).probe_capabilities(),
                    session_id=sid,
                )
                msg = (
                    f"Probed {len(caps)} capability row(s) ({sess.protocol_id})."
                    if caps
                    else f"No capability metadata reported ({sess.protocol_id})."
                )
                return lambda: dlg._signals.probe_finished.emit(op_id, caps, msg, "", "", "")  # noqa: SLF001
            except Exception as exc:  # noqa: BLE001
                u_msg, tech = format_diagnostic_error(exc, action="Probe Capabilities")
                ek = dashboard_analytics.classify_diagnostic_error(exc)
                return lambda u=u_msg, t=tech, k=ek: dlg._signals.probe_finished.emit(  # noqa: SLF001
                    op_id, None, "", u, t, k
                )

        _start_target_worker(
            dlg, _run_sess, initial_status=f"Probing capabilities ({sess.protocol_id})..."
        )
        return

    tgt = dlg.current_target()
    if tgt is None:
        dlg._set_status("Select an active session or module to probe capabilities.")  # noqa: SLF001
        return
    if not dlg._ensure_bus_available():  # noqa: SLF001
        return
    adapter = dlg._adapter_snapshot()  # noqa: SLF001

    def _run_tgt(op_id: int) -> Callable[[], None]:
        try:
            caps = run_ecu_tools_on_target(dlg, tgt, adapter, lambda p: p.probe_capabilities())
            msg = (
                f"Probed {len(caps)} capability row(s) from {tgt.name}."
                if caps
                else f"No capability metadata reported by {tgt.name}."
            )
            return lambda: dlg._signals.probe_finished.emit(op_id, caps, msg, "", "", "")  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001
            u_msg, tech = format_diagnostic_error(
                exc, action="Probe Capabilities", target_name=tgt.name
            )
            ek = dashboard_analytics.classify_diagnostic_error(exc)
            return lambda u=u_msg, t=tech, k=ek: dlg._signals.probe_finished.emit(  # noqa: SLF001
                op_id, None, "", u, t, k
            )

    _start_target_worker(dlg, _run_tgt, initial_status=f"Probing capabilities on {tgt.name}...")


def start_refresh_ltv_worker(dlg: EcuToolsDialog) -> None:
    sess = dlg.current_session()
    model = getattr(dlg.controller, "model", None)
    ssm_profile = dlg._ssm_profile  # noqa: SLF001
    if sess is not None:
        if not _ensure_ecu_not_bus_exclusive(dlg):
            return
        sid = capture_session_id(dlg.controller, sess)

        def _run_sess(op_id: int) -> Callable[[], None]:
            try:
                snap = run_with_borrowed_session(
                    dlg.controller,
                    sess,
                    lambda s: EcuToolsProvider(s).read_learning_table_values(
                        ssm_profile=ssm_profile,
                        model=None,
                        allow_model_fallback=False,
                    ),
                    session_id=sid,
                )
                msg = snap.note or f"LTV updated ({snap.protocol_id})."
                return lambda: dlg._signals.ltv_finished.emit(op_id, snap, msg, "", "", "")  # noqa: SLF001
            except Exception as exc:  # noqa: BLE001
                u_msg, tech = format_diagnostic_error(exc, action="Refresh LTV")
                ek = dashboard_analytics.classify_diagnostic_error(exc)
                return lambda u=u_msg, t=tech, k=ek: dlg._signals.ltv_finished.emit(  # noqa: SLF001
                    op_id, None, "", u, t, k
                )

        _start_target_worker(dlg, _run_sess, initial_status=f"Reading LTV ({sess.protocol_id})...")
        return

    tgt = dlg.current_target()
    if tgt is None:
        try:
            snap = EcuToolsProvider(None).read_learning_table_values(model=model)
        except Exception as exc:  # noqa: BLE001
            dashboard_analytics.track(
                "ecu_tools_action",
                {
                    "action": "read_ltv",
                    "outcome": "failed",
                    "error_kind": dashboard_analytics.classify_diagnostic_error(exc),
                },
            )
            u_msg, tech = format_diagnostic_error(exc, action="Refresh LTV")
            dlg._set_status(u_msg or "Refresh LTV failed.", tech)  # noqa: SLF001
            return
        dashboard_analytics.track("ecu_tools_action", {"action": "read_ltv", "outcome": "ok"})
        dlg._apply_ltv_snapshot(snap, snap.note or f"LTV updated ({snap.protocol_id}).")  # noqa: SLF001
        return
    if not dlg._ensure_bus_available():  # noqa: SLF001
        return
    adapter = dlg._adapter_snapshot()  # noqa: SLF001

    def _run_tgt(op_id: int) -> Callable[[], None]:
        try:
            snap = run_ecu_tools_on_target(
                dlg,
                tgt,
                adapter,
                lambda p: p.read_learning_table_values(
                    ssm_profile=ssm_profile,
                    model=None,
                    allow_model_fallback=False,
                ),
            )
            msg = snap.note or f"LTV updated ({tgt.name})."
            return lambda: dlg._signals.ltv_finished.emit(op_id, snap, msg, "", "", "")  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001
            u_msg, tech = format_diagnostic_error(exc, action="Refresh LTV", target_name=tgt.name)
            ek = dashboard_analytics.classify_diagnostic_error(exc)
            return lambda u=u_msg, t=tech, k=ek: dlg._signals.ltv_finished.emit(  # noqa: SLF001
                op_id, None, "", u, t, k
            )

    _start_target_worker(dlg, _run_tgt, initial_status=f"Reading LTV from {tgt.name}...")


def _emit_reset_ok(dlg: EcuToolsDialog, op_id: int, detail: str) -> Callable[[], None]:
    return lambda: dlg._signals.reset_finished.emit(op_id, True, detail, "", "", "")  # noqa: FBT003, SLF001


def _emit_reset_error(
    dlg: EcuToolsDialog, op_id: int, err: str, tech: str, error_kind: str = ""
) -> Callable[[], None]:
    return lambda: dlg._signals.reset_finished.emit(op_id, False, "", err, tech, error_kind)  # noqa: FBT003, SLF001


def _start_reset_session_worker(
    dlg: EcuToolsDialog,
    sess: ProtocolSession,
    *,
    mode: str,
    mode_label: str,
) -> None:
    if not _ensure_ecu_not_bus_exclusive(dlg):
        return
    if not dlg._confirm_reset_prompt(mode_label, f"ECU ({sess.protocol_id})"):  # noqa: SLF001
        return
    if not _ensure_ecu_not_bus_exclusive(dlg):
        return
    sid = capture_session_id(dlg.controller, sess)

    def _run_sess(op_id: int) -> Callable[[], None]:
        try:
            detail = run_with_borrowed_session(
                dlg.controller,
                sess,
                lambda s: EcuToolsProvider(s).reset_ecu(mode=mode, confirmed=True),
                mutating=True,
                session_id=sid,
            )
            emit_ecu_reset_lifecycle(dlg.controller)
            return _emit_reset_ok(dlg, op_id, detail)
        except Exception as exc:  # noqa: BLE001
            u_msg, tech = format_diagnostic_error(exc, action="ECU Reset")
            return _emit_reset_error(
                dlg, op_id, u_msg, tech, dashboard_analytics.classify_diagnostic_error(exc)
            )

    _start_target_worker(dlg, _run_sess, initial_status=f"Executing reset ({sess.protocol_id})...")


def start_reset_worker(dlg: EcuToolsDialog) -> None:
    mode = str(dlg.reset_mode_combo.currentData() or "learned")
    mode_label = dlg.reset_mode_combo.currentText()
    sess = dlg.current_session()
    if sess is not None:
        _start_reset_session_worker(dlg, sess, mode=mode, mode_label=mode_label)
        return

    tgt = dlg.current_target()
    if tgt is None:
        dlg._set_status("Select an active session or module to execute reset.")  # noqa: SLF001
        return
    if not dlg._confirm_reset_prompt(mode_label, tgt.name) or not dlg._ensure_bus_available():  # noqa: SLF001
        return
    adapter = dlg._adapter_snapshot()  # noqa: SLF001

    def _run_tgt(op_id: int) -> Callable[[], None]:
        try:
            detail = run_ecu_tools_on_target(
                dlg, tgt, adapter, lambda p: p.reset_ecu(mode=mode, confirmed=True)
            )
            emit_ecu_reset_lifecycle(dlg.controller)
            return _emit_reset_ok(dlg, op_id, detail)
        except Exception as exc:  # noqa: BLE001
            u_msg, tech = format_diagnostic_error(exc, action="ECU Reset", target_name=tgt.name)
            return _emit_reset_error(
                dlg, op_id, u_msg, tech, dashboard_analytics.classify_diagnostic_error(exc)
            )

    _start_target_worker(dlg, _run_tgt, initial_status=f"Executing reset on {tgt.name}...")


def _sync_exec_info(dlg: EcuToolsDialog) -> EcuInfo | None:
    sess = dlg.current_session()
    if sess is not None:
        if not _ensure_ecu_not_bus_exclusive(dlg):
            return None
        with bus_exclusive_lease(dlg.controller, "ecu_tools"):
            return run_with_borrowed_session(
                dlg.controller, sess, lambda s: EcuToolsProvider(s).read_ecu_info()
            )
    tgt = dlg.current_target()
    if tgt is None or not dlg._ensure_bus_available():  # noqa: SLF001
        return None
    return run_ecu_tools_on_target(dlg, tgt, dlg._adapter_snapshot(), lambda p: p.read_ecu_info())  # noqa: SLF001


def _sync_exec_probe(dlg: EcuToolsDialog) -> dict[str, str] | None:
    sess = dlg.current_session()
    if sess is not None:
        if not _ensure_ecu_not_bus_exclusive(dlg):
            return None
        with bus_exclusive_lease(dlg.controller, "ecu_tools"):
            return run_with_borrowed_session(
                dlg.controller, sess, lambda s: EcuToolsProvider(s).probe_capabilities()
            )
    tgt = dlg.current_target()
    if tgt is None or not dlg._ensure_bus_available():  # noqa: SLF001
        return None
    return run_ecu_tools_on_target(
        dlg,
        tgt,
        dlg._adapter_snapshot(),  # noqa: SLF001
        lambda p: p.probe_capabilities(),
    )


def _sync_exec_ltv(dlg: EcuToolsDialog) -> LearningTableSnapshot | None:
    sess = dlg.current_session()
    model = getattr(dlg.controller, "model", None)
    ssm_profile = dlg._ssm_profile  # noqa: SLF001
    if sess is not None:
        if not _ensure_ecu_not_bus_exclusive(dlg):
            return None
        with bus_exclusive_lease(dlg.controller, "ecu_tools"):
            return run_with_borrowed_session(
                dlg.controller,
                sess,
                lambda s: EcuToolsProvider(s).read_learning_table_values(
                    ssm_profile=ssm_profile,
                    model=None,
                    allow_model_fallback=False,
                ),
            )
    tgt = dlg.current_target()
    if tgt is None:
        return EcuToolsProvider(None).read_learning_table_values(model=model)
    if not dlg._ensure_bus_available():  # noqa: SLF001
        return None
    return run_ecu_tools_on_target(
        dlg,
        tgt,
        dlg._adapter_snapshot(),  # noqa: SLF001
        lambda p: p.read_learning_table_values(
            ssm_profile=ssm_profile, model=None, allow_model_fallback=False
        ),
    )


def _sync_exec_reset_session(
    dlg: EcuToolsDialog,
    sess: ProtocolSession,
    mode: str,
    mode_label: str,
) -> tuple[bool, str]:
    if not _ensure_ecu_not_bus_exclusive(dlg):
        return False, ""
    if not dlg._confirm_reset_prompt(mode_label, f"ECU ({sess.protocol_id})"):  # noqa: SLF001
        return False, "ECU Reset cancelled by operator."
    if not _ensure_ecu_not_bus_exclusive(dlg):
        return False, ""
    with bus_exclusive_lease(dlg.controller, "ecu_tools"):
        detail = run_with_borrowed_session(
            dlg.controller,
            sess,
            lambda s: EcuToolsProvider(s).reset_ecu(mode=mode, confirmed=True),
            mutating=True,
        )
    return True, detail


def _sync_exec_reset(dlg: EcuToolsDialog, mode: str, mode_label: str) -> tuple[bool, str]:
    sess = dlg.current_session()
    if sess is not None:
        return _sync_exec_reset_session(dlg, sess, mode, mode_label)
    tgt = dlg.current_target()
    if tgt is None:
        return False, "No active diagnostic session."
    if not dlg._confirm_reset_prompt(mode_label, tgt.name):  # noqa: SLF001
        return False, "ECU Reset cancelled by operator."
    if not dlg._ensure_bus_available():  # noqa: SLF001
        return False, ""
    detail = run_ecu_tools_on_target(
        dlg,
        tgt,
        dlg._adapter_snapshot(),  # noqa: SLF001
        lambda p: p.reset_ecu(mode=mode, confirmed=True),
    )
    return True, detail


__all__ = [
    "_EcuToolsWorkerSignals",
    "_sync_exec_info",
    "_sync_exec_ltv",
    "_sync_exec_probe",
    "_sync_exec_reset",
    "capture_session_id",
    "emit_ecu_reset_lifecycle",
    "ensure_ecu_tools_bus_available",
    "format_ecu_info_clipboard",
    "run_ecu_tools_on_target",
    "run_with_borrowed_session",
    "start_probe_capabilities_worker",
    "start_read_info_worker",
    "start_refresh_ltv_worker",
    "start_reset_worker",
]
