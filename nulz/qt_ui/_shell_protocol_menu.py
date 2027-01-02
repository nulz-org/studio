"""Connect dropdown menu, ECU -> Diagnostic Polling submenu, and protocol target helpers."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

from PySide6.QtGui import QAction

from nulz.protocols import LoggerXmlDefinition, format_logger_xml_summary
from nulz.settings import normalize_path_str

if TYPE_CHECKING:
    from PySide6.QtWidgets import QMenu

    from nulz.diagnostics import DiagnosticTargetSpec
    from nulz.qt_ui.shell import DashboardMainWindow


class LoggerXmlSettingsKwargs(TypedDict):
    logger_xml_path: str
    logger_xml_summary: str
    logger_xml_error: str
    logger_xml_start_dir: str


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
    """Keep Connect tooltip and Channels dock Poll button aligned."""
    from nulz.qt_ui._shell_onboarding import (  # noqa: PLC0415
        format_adapter_target_short,
        format_connect_tooltip,
    )

    demo_on = bool(getattr(window, "_demo", False))
    connect_mode = str(getattr(window, "_connect_mode", "can") or "can")
    tgt = (
        find_live_polling_target(window, getattr(window, "_connect_target_id", ""))
        if connect_mode == "protocol"
        else None
    )
    fmt_ch = getattr(window, "_format_channel_display", None)
    ch_disp = str(fmt_ch()) if callable(fmt_ch) else str(getattr(window, "_channel", "") or "")
    adapter_short, adapter_configured = format_adapter_target_short(
        str(getattr(window, "_transport_provider", "") or ""),
        str(getattr(window, "_transport_interface", "") or ""),
        ch_disp,
        demo=demo_on,
        demo_name=str(getattr(window.controller, "active_demo_source_name", "") or ""),
    )
    tip = format_connect_tooltip(
        connected=connected,
        demo=demo_on,
        connect_mode=connect_mode,
        target_name=tgt.name if tgt is not None else "",
        adapter_short=adapter_short,
        adapter_configured=adapter_configured,
    )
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


def logger_xml_settings_kwargs(window: DashboardMainWindow) -> LoggerXmlSettingsKwargs:
    """Build RomRaider ``logger.xml`` kwargs for ``SettingsDialog``."""
    defn = getattr(window.controller, "logger_xml_definition", None)
    return {
        "logger_xml_path": str(getattr(window.controller.settings, "logger_xml_path", "") or ""),
        "logger_xml_summary": (
            format_logger_xml_summary(defn) if isinstance(defn, LoggerXmlDefinition) else ""
        ),
        "logger_xml_error": str(getattr(window.controller, "logger_xml_error", "") or ""),
        "logger_xml_start_dir": window.dialog_dir("defs"),
    }


def open_dynamic_watch_dialog(window: DashboardMainWindow) -> None:
    """Open DynamicWatchDialog wired to the main window's protocol connect & refresh hooks."""
    if window.bus_exclusive_active:
        return
    from nulz.qt_ui.dialogs import DynamicWatchDialog  # noqa: PLC0415

    dlg = DynamicWatchDialog(
        window.controller,
        on_connect_protocol_target=lambda tgt: start_protocol_target_checked(window, tgt),
        on_watch_changed=window._on_dynamic_watch_changed,  # noqa: SLF001
        parent=window,
    )
    try:
        dlg.exec()
    finally:
        dlg.deleteLater()


def apply_logger_xml_setting(
    window: DashboardMainWindow,
    new_path: str,
    *,
    parsed_def: object | None = None,
    unit_system: str | None = None,
) -> tuple[str, str | None]:
    """Load or clear ``logger.xml`` when changed via Settings; return ``(path, toast)``."""
    prev_path = normalize_path_str(getattr(window.controller.settings, "logger_xml_path", ""))
    cleaned = normalize_path_str(new_path)
    preloaded = parsed_def if isinstance(parsed_def, LoggerXmlDefinition) else None
    if cleaned == prev_path and preloaded is None:
        return prev_path, None
    if not cleaned:
        had_state = window.controller.clear_logger_xml()
        return "", ("Cleared RomRaider logger.xml" if had_state else None)
    resolved = str(Path(cleaned).expanduser())
    try:
        defn = window.controller.load_logger_xml(
            preloaded if preloaded is not None else resolved,
            unit_system=unit_system,
        )
    except (OSError, ValueError) as exc:
        window.toasts.push(f"Failed to load RomRaider logger.xml: {exc}")
        window.play_cue("error")
        return prev_path, None
    window.remember_dialog_dir("defs", resolved)
    return resolved, f"Loaded {Path(resolved).name} \u00b7 {format_logger_xml_summary(defn)}"


def open_load_logger_xml_dialog(window: DashboardMainWindow) -> bool:
    """Prompt for a RomRaider ``logger.xml`` file, persist path, and reload immediately."""
    if window.bus_exclusive_active:
        return False
    start_dir = window.dialog_dir("defs")
    if not start_dir:
        cur = str(getattr(window.controller.settings, "logger_xml_path", "") or "").strip()
        if cur:
            parent_dir = Path(cur).expanduser().parent
            if parent_dir.is_dir():
                start_dir = str(parent_dir)
    chosen, _flt = window.services.dialogs.open_file(
        window,
        "Load RomRaider logger.xml",
        start_dir,
        "RomRaider Logger XML (*.xml);;All Files (*)",
    )
    if not chosen:
        return False
    window.remember_dialog_dir("defs", chosen)
    resolved = str(Path(chosen).expanduser())
    try:
        defn = window.controller.load_logger_xml(resolved)
    except (OSError, ValueError) as exc:
        window.toasts.push(f"Failed to load RomRaider logger.xml: {exc}")
        window.play_cue("error")
        return False
    window.controller.store_settings(logger_xml_path=resolved)
    window.controller.flush_settings(timeout=1.5)
    window._sync_workspace_ui()  # noqa: SLF001
    window._sync_menu_states(force=True)  # noqa: SLF001
    window.toasts.push(f"Loaded {Path(resolved).name} \u00b7 {format_logger_xml_summary(defn)}")
    return True
