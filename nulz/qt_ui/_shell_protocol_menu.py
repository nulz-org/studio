"""Connect dropdown menu, ECU -> Diagnostic Polling submenu, and protocol target helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtGui import QAction

if TYPE_CHECKING:
    from PySide6.QtWidgets import QMenu

    from nulz.diagnostics import DiagnosticTargetSpec
    from nulz.qt_ui.shell import DashboardMainWindow


def find_live_polling_target(
    window: DashboardMainWindow,
    target_id: str,
) -> DiagnosticTargetSpec | None:
    tid = (target_id or "").strip().lower()
    if not tid:
        return None
    for tgt in window.controller.live_polling_targets():
        if tgt.target_id.strip().lower() == tid:
            return tgt
    return None


def start_protocol_target_checked(
    window: DashboardMainWindow,
    target: DiagnosticTargetSpec,
) -> bool:
    window._dismiss_connection_error_toast()  # noqa: SLF001
    ok = window.controller.start_protocol_target(
        target,
        channel=window._channel,  # noqa: SLF001
        provider_id=window._transport_provider,  # noqa: SLF001
        interface=window._transport_interface,  # noqa: SLF001
        bitrate=window._bitrate,  # noqa: SLF001
        transport_options=dict(window._transport_options),  # noqa: SLF001
    )
    if ok:
        window._demo = False  # noqa: SLF001
        window._connect_mode = "protocol"  # noqa: SLF001
        window._connect_target_id = target.target_id  # noqa: SLF001
    elif not window.controller.source_is_active():
        window._show_connection_error_toast(window.controller.source_detail)  # noqa: SLF001
    window._sync_menu_states(force=True)  # noqa: SLF001
    return ok


def reconnect_primary_protocol_if_active(window: DashboardMainWindow) -> bool:
    """Reconnect active primary protocol target after adapter changes (or stop if incompatible)."""
    if not window.controller.has_primary_protocol_session():
        return False
    meta = window.controller.primary_protocol_meta()
    tid = (
        meta.target_id
        if meta is not None
        else getattr(window.controller, "_primary_protocol_target_id", "")
    )
    tgt = find_live_polling_target(window, tid)
    if tgt is not None:
        ok_p, _err_p, _hint = window.controller.validate_protocol_target_transport(
            tgt,
            window._transport_provider,  # noqa: SLF001
            window._transport_interface,  # noqa: SLF001
        )
        if ok_p:
            start_protocol_target_checked(window, tgt)
            return True
    window._connect_mode = "can"  # noqa: SLF001
    window._connect_target_id = ""  # noqa: SLF001
    window.controller.stop_source()
    window._sync_menu_states(force=True)  # noqa: SLF001
    return True


def open_protocol_parameters_dialog(window: DashboardMainWindow) -> bool:
    if window.bus_exclusive_active:
        return False
    session = window.controller.primary_protocol_session()
    meta = window.controller.primary_protocol_meta()
    if session is None:
        sessions = getattr(window.controller, "_protocol_sessions", {})
        if sessions:
            first_sid, first_entry = next(iter(sessions.items()))
            session = first_entry[0]
            meta = window.controller.protocol_session_meta(first_sid)
    if session is None:
        window.toasts.push("No active diagnostic polling session.")
        return False
    from nulz.qt_ui.dialogs.protocol_params_dialog import (  # noqa: PLC0415
        ProtocolParametersDialog,
    )

    label = meta.display_name if (meta is not None and meta.display_name) else ""
    dlg = ProtocolParametersDialog(session, session_label=label, parent=window)
    try:
        accepted = dlg.exec() == dlg.DialogCode.Accepted
    finally:
        dlg.deleteLater()
    if accepted:
        window.toasts.push(
            f"Updated poll parameters ({len(session.selected_parameters())} selected)"
        )
        window._sync_menu_states(force=True)  # noqa: SLF001
    return accepted


def sync_connect_tooltip_and_channels_dock(
    window: DashboardMainWindow,
    *,
    connected: bool,
    flashing: bool,
) -> None:
    """Keep Connect tooltip and Channels dock Poll Parameters button aligned with session state."""
    if connected:
        tip = "Disconnect (F5)"
    elif getattr(window, "_demo", False):
        tip = "Connect: Demo (F5)"
    elif getattr(window, "_connect_mode", "can") == "protocol":
        tgt = find_live_polling_target(window, getattr(window, "_connect_target_id", ""))
        tip = f"Connect: {tgt.name} (F5)" if tgt is not None else "Connect: ECU Polling (F5)"
    else:
        tip = "Connect: CAN Bus Stream (F5)"
    act_connect = getattr(window, "act_connect", None)
    if act_connect is not None and act_connect.toolTip() != tip:
        act_connect.setToolTip(tip)

    dock = getattr(window, "channel_dock", None)
    if dock is None or not hasattr(dock, "set_protocol_poll_summary"):
        return
    if hasattr(dock, "set_dynamic_watch_summary"):
        wm = getattr(window.controller, "watch_manager", None)
        snap = wm.snapshot() if wm is not None else None
        dock.set_dynamic_watch_summary(
            available=bool(wm is not None and wm.has_providers()),
            active=bool(snap is not None and snap.active),
            signal_count=int(snap.signal_count) if snap is not None else 0,
            enabled=not flashing,
        )
    session = window.controller.primary_protocol_session()
    if session is None:
        sessions = getattr(window.controller, "_protocol_sessions", {})
        if sessions:
            session = next(iter(sessions.values()))[0]
    if session is None:
        dock.set_protocol_poll_summary(active=False)
        return
    sel_cnt = len(session.selected_parameters())
    avail_cnt = len(session.available_parameters())
    dock.set_protocol_poll_summary(
        active=True,
        selected_count=sel_cnt,
        total_count=avail_cnt,
        enabled=not flashing,
    )


def reconnect_after_settings_change(
    window: DashboardMainWindow,
    *,
    prev_demo: bool,
    prev_demo_source: str,
    prev_conn: tuple[object, ...],
) -> None:
    """Reconnect or stop active telemetry after Connection settings edits."""
    if window._demo != prev_demo:  # noqa: SLF001
        if window._demo:  # noqa: SLF001
            window._start_demo_checked()  # noqa: SLF001
        else:
            window.controller.stop_source()
        return
    if (
        window._demo  # noqa: SLF001
        and window._demo_source != prev_demo_source  # noqa: SLF001
        and window.controller.player is None
    ):
        window._start_demo_checked()  # noqa: SLF001
        return
    cur_conn = window._current_connection_snapshot()  # noqa: SLF001
    if (
        cur_conn != prev_conn
        and window.controller.source_is_active()
        and not window._demo  # noqa: SLF001
        and window.controller.player is None
    ):
        if window._connect_mode == "protocol":  # noqa: SLF001
            tgt = find_live_polling_target(window, window._connect_target_id)  # noqa: SLF001
            if tgt is not None:
                ok_t, _err_t, _hint = window.controller.validate_protocol_target_transport(
                    tgt,
                    window._transport_provider,  # noqa: SLF001
                    window._transport_interface,  # noqa: SLF001
                )
                if ok_t:
                    start_protocol_target_checked(window, tgt)
                    return
            window._connect_mode = "can"  # noqa: SLF001
            window._connect_target_id = ""  # noqa: SLF001
            window.controller.stop_source()
            return
        ok_live, _err_live, _np, _ni = window.controller.validate_live_can_transport(
            window._transport_provider,  # noqa: SLF001
            window._effective_live_interface(),  # noqa: SLF001
        )
        if ok_live:
            window._start_live_transport()  # noqa: SLF001
        else:
            window.controller.stop_source()


def _resolve_menu_selection(window: DashboardMainWindow) -> tuple[bool, bool, str]:
    active_mode = window.controller.connection_mode()
    active_proto_meta = window.controller.primary_protocol_meta()
    is_active_bus = active_mode in {"live", "protocol"}
    if active_mode == "protocol":
        active_tid = (
            active_proto_meta.target_id.strip().lower()
            if active_proto_meta is not None
            else str(getattr(window.controller, "_primary_protocol_target_id", "") or "")
            .strip()
            .lower()
        )
    elif active_mode == "live":
        active_tid = ""
    else:
        active_tid = window._connect_target_id.strip().lower()  # noqa: SLF001
    raw_checked = (
        active_mode == "live" if is_active_bus else window._connect_mode == "can"  # noqa: SLF001
    )
    proto_checked = (
        active_mode == "protocol" if is_active_bus else window._connect_mode == "protocol"  # noqa: SLF001
    )
    return raw_checked, proto_checked, active_tid


def populate_diagnostic_polling_menu(
    window: DashboardMainWindow,
    menu: QMenu,
) -> None:
    menu.clear()
    bus_busy = bool(window.bus_exclusive_active or window.controller.player is not None)
    can_raw = window.live_can_mode_selected
    raw_checked, proto_mode_checked, active_tid = _resolve_menu_selection(window)
    raw_act = QAction("CAN Bus Stream (Broadcast)", menu)
    raw_act.setCheckable(True)
    raw_act.setChecked(raw_checked)
    raw_act.setEnabled(can_raw and not bus_busy)
    if not can_raw:
        raw_act.setToolTip(
            f"CAN Bus Stream is unavailable on {window._transport_provider}/"  # noqa: SLF001
            f"{window._transport_interface}."  # noqa: SLF001
        )
    raw_act.triggered.connect(lambda _c=False: window.select_raw_can_mode())
    menu.addAction(raw_act)
    menu.addSeparator()

    targets = window.controller.live_polling_targets()
    if not targets:
        empty_act = menu.addAction("No live polling targets available")
        empty_act.setEnabled(False)
    else:
        for tgt in targets:
            ok_t, err_t, _hint = window.controller.validate_protocol_target_transport(
                tgt,
                window._transport_provider,  # noqa: SLF001
                window._transport_interface,  # noqa: SLF001
            )
            act = QAction(tgt.name, menu)
            act.setCheckable(True)
            act.setChecked(proto_mode_checked and tgt.target_id.strip().lower() == active_tid)
            act.setEnabled(ok_t and not bus_busy)
            if not ok_t and err_t:
                act.setToolTip(err_t)
            elif tgt.description:
                act.setToolTip(tgt.description)
            tid = tgt.target_id
            act.triggered.connect(lambda _c=False, t=tid: window.connect_protocol_target(t))
            menu.addAction(act)

    menu.addSeparator()
    params_act = QAction("Select Poll Parameters...", menu)
    params_act.setEnabled(
        bool(window.controller.active_protocol_sessions()) and not window.bus_exclusive_active
    )
    params_act.triggered.connect(lambda _c=False: window.open_protocol_parameters_dialog())
    menu.addAction(params_act)
    conn_act = QAction("Telemetry Source Settings...", menu)
    conn_act.setEnabled(not window.bus_exclusive_active)
    conn_act.triggered.connect(lambda _c=False: window.open_settings_dialog(section="telemetry"))
    menu.addAction(conn_act)
