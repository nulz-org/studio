"""Singleton lifecycle, live sync, and clean shutdown for modeless operational tool dialogs."""

from __future__ import annotations

import contextlib
from dataclasses import replace
from typing import TYPE_CHECKING, Any, TypeVar

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QWidget

from nulz import settings as dashboard_settings

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from nulz.qt_ui.dialogs._settings_dialog_apply import GeneralSettingsValues
    from nulz.qt_ui.shell import DashboardMainWindow
    from nulz.updater import InstallSafetyState

_R = TypeVar("_R")

MODELESS_DIALOG_ATTRS: tuple[str, ...] = (
    "_active_settings_dialog",
    "_active_dtc_dialog",
    "_active_ecu_tools_dialog",
    "_active_service_functions_dialog",
    "_active_update_dialog",
)


def is_modal_parent(window: DashboardMainWindow, parent: QWidget | None) -> bool:
    """Return True when ``parent`` is an active modal child dialog requiring a modal sub-dialog."""
    if parent is None or parent is window:
        return False
    if parent is getattr(window, "_active_flash_dialog", None):
        return True
    is_modal_fn = getattr(parent, "isModal", None)
    return bool(callable(is_modal_fn) and is_modal_fn())


def reveal_singleton_dialog(
    window: DashboardMainWindow,
    attr_name: str,
    *,
    before_raise: Callable[[Any], None] | None = None,
) -> bool:
    """Bring an already-open singleton dialog to the front; clear stale C++ refs on error."""
    existing = getattr(window, attr_name, None)
    if existing is None:
        return False
    try:
        if before_raise is not None:
            before_raise(existing)
        is_min_fn = getattr(existing, "isMinimized", None)
        if callable(is_min_fn) and is_min_fn():
            show_normal_fn = getattr(existing, "showNormal", None)
            if callable(show_normal_fn):
                show_normal_fn()
        existing.raise_()
        existing.activateWindow()
    except RuntimeError:
        setattr(window, attr_name, None)
        return False
    return True


def _apply_non_modal_flags(dlg: Any) -> None:  # noqa: ANN401
    set_modal_fn = getattr(dlg, "setModal", None)
    if callable(set_modal_fn):
        set_modal_fn(False)
    set_modality_fn = getattr(dlg, "setWindowModality", None)
    if callable(set_modality_fn):
        set_modality_fn(Qt.WindowModality.NonModal)


def _raise_and_activate(dlg: Any) -> None:  # noqa: ANN401
    raise_fn = getattr(dlg, "raise_", None)
    if callable(raise_fn):
        raise_fn()
    activate_fn = getattr(dlg, "activateWindow", None)
    if callable(activate_fn):
        activate_fn()


def _connect_optional_signal(dlg: Any, signal_name: str, slot: Callable[..., Any]) -> None:  # noqa: ANN401
    sig = getattr(dlg, signal_name, None)
    if sig is not None and callable(getattr(sig, "connect", None)):
        sig.connect(slot)


def show_modeless_singleton(
    window: DashboardMainWindow,
    attr_name: str,
    dlg: Any,  # noqa: ANN401
    *,
    on_finished: Callable[[Any, int], object] | None = None,
) -> None:
    """Register ``dlg`` as a non-modal singleton window and wire idempotent close cleanup."""
    setattr(window, attr_name, dlg)
    _apply_non_modal_flags(dlg)
    cleaned = False

    def _handle_finished(result_code: int = 0) -> None:
        nonlocal cleaned
        if cleaned:
            return
        cleaned = True
        if getattr(window, attr_name, None) is dlg:
            setattr(window, attr_name, None)
        try:
            if on_finished is not None:
                on_finished(dlg, int(result_code))
        finally:
            with contextlib.suppress(RuntimeError):
                dlg.deleteLater()

    def _handle_destroyed(*_args: object) -> None:
        if getattr(window, attr_name, None) is dlg:
            setattr(window, attr_name, None)

    _connect_optional_signal(dlg, "finished", _handle_finished)
    _connect_optional_signal(dlg, "destroyed", _handle_destroyed)
    dlg.show()
    _raise_and_activate(dlg)


def present_singleton_dialog(
    window: DashboardMainWindow,
    attr_name: str,
    dlg: Any,  # noqa: ANN401
    *,
    modal: bool,
    on_finished: Callable[[Any, int], _R] | None = None,
) -> _R | None:
    """Present ``dlg`` modally when requested by a modal parent, else as a modeless singleton."""
    if modal:
        setattr(window, attr_name, dlg)
        try:
            code = int(dlg.exec())
            return on_finished(dlg, code) if on_finished is not None else None
        finally:
            if getattr(window, attr_name, None) is dlg:
                setattr(window, attr_name, None)
            with contextlib.suppress(RuntimeError):
                dlg.deleteLater()
    show_modeless_singleton(window, attr_name, dlg, on_finished=on_finished)
    return None


def finish_settings_dialog(
    window: DashboardMainWindow,
    dlg: Any,  # noqa: ANN401
    *,
    accepted: bool,
    open_conn_state: tuple[bool, str, tuple[object, ...]],
) -> bool:
    """Apply confirmed SettingsDialog results with concurrent state and bus-exclusivity guards."""
    result_value = getattr(dlg, "result_value", None)
    if not accepted or result_value is None or window.closed:
        return False
    if window.bus_exclusive_active:
        window.toasts.push("Cannot apply settings while an exclusive bus operation is active.")
        return False
    cur_demo = window._demo  # noqa: SLF001
    cur_demo_source = window._demo_source  # noqa: SLF001
    cur_conn = window._current_connection_snapshot()  # noqa: SLF001
    if (
        not bool(getattr(result_value, "connection_modified", True))
        and (cur_demo, cur_demo_source, cur_conn) != open_conn_state
    ):
        result_value = replace(result_value, connection_updated=False)
    window._apply_settings_result(  # noqa: SLF001
        result_value,
        prev_demo=cur_demo,
        prev_demo_source=cur_demo_source,
        prev_conn=cur_conn,
    )
    return True


def build_diag_transport_kwargs(window: DashboardMainWindow) -> dict[str, Any]:
    """Assemble shared transport/bus-guard kwargs for modeless diagnostic tool dialogs."""
    return {
        "transport_registry": window.plugin_host.transports,
        "protocol_registry": window.plugin_host.protocols,
        "diagnostics_registry": window.plugin_host.diagnostics,
        "default_transport_provider": window._transport_provider,  # noqa: SLF001
        "default_interface": window._transport_interface,  # noqa: SLF001
        "default_channel": window._channel,  # noqa: SLF001
        "default_channel_label": window._cached_channel_display_label(),  # noqa: SLF001
        "default_transport_options": dict(window._transport_options),  # noqa: SLF001
        "default_bitrate": window._bitrate,  # noqa: SLF001
        "default_reset_channel": bool(getattr(window.controller, "reset_channel", False)),
        "live_bus_conflict_provider": window._flash_bus_conflict_reason,  # noqa: SLF001
        "on_disconnect_live_bus": window._disconnect_live_bus_for_flashing,  # noqa: SLF001
        "on_open_connection_settings": lambda: window.open_settings_dialog(section="connection"),
        "parent": window,
    }


def sync_open_diagnostic_connection_settings(window: DashboardMainWindow) -> None:
    """Propagate updated adapter settings to all open diagnostic and flash dialogs."""
    for attr_name in (
        "_active_flash_dialog",
        "_active_dtc_dialog",
        "_active_ecu_tools_dialog",
        "_active_service_functions_dialog",
    ):
        dlg = getattr(window, attr_name, None)
        if dlg is None:
            continue
        try:
            dlg.sync_connection_settings(
                provider_id=window._transport_provider,  # noqa: SLF001
                interface=window._transport_interface,  # noqa: SLF001
                channel=window._channel,  # noqa: SLF001
                bitrate=window._bitrate,  # noqa: SLF001
                channel_label=window._cached_channel_display_label(),  # noqa: SLF001
                transport_options=dict(window._transport_options),  # noqa: SLF001
            )
        except RuntimeError:
            setattr(window, attr_name, None)


def update_dialog_safety_state(window: DashboardMainWindow) -> InstallSafetyState:
    """Extend ``install_safety_state`` for UpdateDialog when Flash/Plugins dialogs are open."""
    base = window.install_safety_state()
    flash_open = getattr(window, "_active_flash_dialog", None) is not None
    plugins_open = getattr(window, "_active_plugins_dialog", None) is not None
    if not flash_open and not plugins_open:
        return base
    return replace(
        base,
        flashing=base.flashing or flash_open,
        plugin_settings_dialog_open=base.plugin_settings_dialog_open or plugins_open,
    )


def handle_open_update_singleton_guards(
    window: DashboardMainWindow,
    *,
    modal_mode: bool,
    auto_check: bool | None,
    initial_preferences: tuple[bool, str, str] | None,
) -> bool:
    """Handle existing UpdateDialog singleton/modal/prefs-reopen logic; return True if handled."""
    if modal_mode:
        return prepare_update_for_modal_parent(window, auto_check=auto_check)
    if initial_preferences is not None and reconcile_open_update_dialog_prefs(
        window, initial_preferences
    ):
        return True
    return reveal_singleton_dialog(
        window,
        "_active_update_dialog",
        before_raise=lambda existing: _refresh_update_dialog_if_requested(
            existing, auto_check=auto_check
        ),
    )


def is_update_dialog_busy(dlg: Any) -> bool:  # noqa: ANN401
    """Return True when UpdateDialog is downloading or installing an app or plugin update."""
    return bool(
        getattr(dlg, "_downloading", False)
        or getattr(dlg, "_installing", False)
        or getattr(dlg, "_plugin_downloading", False)
        or getattr(dlg, "_plugin_applying", False)
    )


def is_update_mutation_active(window: DashboardMainWindow) -> bool:
    """Return True while an app update install or plugin update apply is actively running."""
    if bool(getattr(window, "_plugin_apply_in_flight", False)):
        return True
    upd = getattr(window, "_active_update_dialog", None)
    if upd is None:
        return False
    return bool(getattr(upd, "_installing", False) or getattr(upd, "_plugin_applying", False))


def update_prefs_blocker_reason(window: DashboardMainWindow) -> str:
    """Return a blocker message if Software Updates is busy with a download or installation."""
    upd = getattr(window, "_active_update_dialog", None)
    if upd is not None and is_update_dialog_busy(upd):
        return (
            "Cannot change update preferences while Software Updates is downloading "
            "or installing an update."
        )
    return ""


def _refresh_update_dialog_if_requested(existing: Any, *, auto_check: bool | None) -> None:  # noqa: ANN401
    if (
        auto_check is True
        and not getattr(existing, "_checking", False)
        and callable(getattr(existing, "start_check", None))
    ):
        existing.start_check()


def prepare_update_for_modal_parent(
    window: DashboardMainWindow,
    *,
    auto_check: bool | None,
) -> bool:
    """Handle an existing Software Updates dialog when opened from a modal parent.

    Returns True when the request was already handled (revealed modal or blocked because busy).
    """
    existing = getattr(window, "_active_update_dialog", None)
    if existing is None:
        return False
    try:
        is_modal_fn = getattr(existing, "isModal", None)
        if callable(is_modal_fn) and is_modal_fn():
            return reveal_singleton_dialog(
                window,
                "_active_update_dialog",
                before_raise=lambda d: _refresh_update_dialog_if_requested(
                    d, auto_check=auto_check
                ),
            )
        if is_update_dialog_busy(existing):
            window.toasts.push("Software Updates is busy with an active download or installation.")
            return True
        existing.reject()
    except RuntimeError:
        pass
    if getattr(window, "_active_update_dialog", None) is existing:
        window._active_update_dialog = None  # noqa: SLF001
    return False


def _update_dialog_prefs_match(
    existing: Any,  # noqa: ANN401
    desired: tuple[bool, str, str],
) -> bool:
    if not all(
        hasattr(existing, attr) for attr in ("_auto_check_updates", "_channel", "_skipped_version")
    ):
        return True
    cur = (
        bool(existing._auto_check_updates),  # noqa: SLF001
        dashboard_settings.normalize_update_channel(existing._channel),  # noqa: SLF001
        dashboard_settings.normalize_skipped_version(existing._skipped_version),  # noqa: SLF001
    )
    want = (
        bool(desired[0]),
        dashboard_settings.normalize_update_channel(desired[1]),
        dashboard_settings.normalize_skipped_version(desired[2]),
    )
    return cur == want


def reconcile_open_update_dialog_prefs(
    window: DashboardMainWindow,
    desired: tuple[bool, str, str],
) -> bool:
    """Close an idle modeless UpdateDialog when preferences changed; return True if blocked."""
    existing = getattr(window, "_active_update_dialog", None)
    if existing is None:
        return False
    try:
        if _update_dialog_prefs_match(existing, desired):
            return False
        if is_update_dialog_busy(existing):
            window.toasts.push(
                "Cannot change update preferences while a download or installation is active."
            )
            return True
        existing.reject()
    except RuntimeError:
        if getattr(window, "_active_update_dialog", None) is existing:
            window._active_update_dialog = None  # noqa: SLF001
    return False


def sync_open_update_dialog_after_settings(window: DashboardMainWindow) -> None:
    """Reopen an idle modeless UpdateDialog if Settings changed update preferences."""
    existing = getattr(window, "_active_update_dialog", None)
    if existing is None or window.closed:
        return
    s = window.controller.settings
    desired = (bool(s.auto_check_updates), s.update_channel, s.skipped_version)
    if _update_dialog_prefs_match(existing, desired):
        return
    if reconcile_open_update_dialog_prefs(window, desired):
        return
    if getattr(window, "_active_update_dialog", None) is None and not window.bus_exclusive_active:
        window.open_update_dialog(auto_check=False)


def apply_general_chrome_effects(
    window: DashboardMainWindow,
    *,
    prev_log_level: str,
    fields: frozenset[str] | None,
    changed_keys: list[str],
) -> None:
    """Apply filtered non-visual/chrome settings side effects and sync open UpdateDialog."""
    cur = window.controller.settings
    if fields is None or "log_level" in fields:
        window._apply_log_level(prev_log_level, cur.log_level)  # noqa: SLF001
    if fields is None or "toolbar_button_style" in fields:
        window._apply_toolbar_button_style(cur.toolbar_button_style)  # noqa: SLF001
    if fields is None or "dock_hover_open" in fields:
        window.dock_host.set_hover_open(cur.dock_hover_open)
    upd_changed = any(
        k in changed_keys for k in ("auto_check_updates", "update_channel", "skipped_version")
    )
    if fields is None or upd_changed:
        window._reconcile_available_update()  # noqa: SLF001
    if upd_changed:
        sync_open_update_dialog_after_settings(window)


def build_general_settings_store_kwargs(
    window: DashboardMainWindow,
    general: GeneralSettingsValues,
    *,
    ui_rate: int | None = None,
    extra_store_kwargs: Mapping[str, object] | None = None,
) -> tuple[dict[str, object], list[str], str | None]:
    """Build filtered store_settings kwargs respecting ``general.changed_fields``."""
    from nulz.qt_ui._shell_protocol_menu import apply_logger_xml_setting  # noqa: PLC0415

    prev_settings = window.controller.settings
    fields = general.changed_fields
    new_log_level = dashboard_settings.normalize_log_level(general.log_level)
    norm_scheme = dashboard_settings.normalize_sound_scheme(general.sound_scheme)
    norm_overrides = dashboard_settings.normalize_sound_overrides(general.sound_overrides)
    norm_update_channel = dashboard_settings.normalize_update_channel(general.update_channel)
    logger_toast: str | None = None
    eff_logger_path = prev_settings.logger_xml_path
    if fields is None or "logger_xml_path" in fields:
        eff_unit = (
            general.unit_system
            if (fields is None or "unit_system" in fields)
            else prev_settings.unit_system
        )
        eff_logger_path, logger_toast = apply_logger_xml_setting(
            window,
            general.logger_xml_path,
            parsed_def=general.logger_xml_def,
            unit_system=eff_unit,
        )
    all_values: dict[str, object] = {
        "theme": general.theme,
        "logs_dir": general.logs_dir,
        "logger_xml_path": eff_logger_path,
        "log_level": new_log_level,
        "telemetry_enabled": bool(general.telemetry_enabled),
        "show_fps_overlay": general.show_fps_overlay,
        "record_trc": general.record_trc,
        "ui_scale": general.ui_scale,
        "unit_system": general.unit_system,
        "sound_effects": bool(general.sound_effects),
        "sound_scheme": norm_scheme,
        "sound_overrides": norm_overrides,
        "auto_check_updates": general.auto_check_updates,
        "update_channel": norm_update_channel,
        "skipped_version": general.skipped_version,
        "toolbar_button_style": general.toolbar_button_style,
        "dock_hover_open": general.dock_hover_open,
    }
    store_kwargs: dict[str, object] = (
        all_values if fields is None else {k: v for k, v in all_values.items() if k in fields}
    )
    changed_keys = sorted(
        key for key, new_val in store_kwargs.items() if getattr(prev_settings, key, None) != new_val
    )
    if "update_channel" in store_kwargs:
        store_kwargs["update_channel_explicit"] = bool(
            prev_settings.update_channel_explicit
            or norm_update_channel != prev_settings.update_channel
        )
    if ui_rate is not None:
        store_kwargs["ui_rate"] = ui_rate
        if prev_settings.ui_rate != ui_rate:
            changed_keys.append("ui_rate")
    if extra_store_kwargs is not None:
        store_kwargs.update(extra_store_kwargs)
    return store_kwargs, changed_keys, logger_toast


def diagnostic_session_sig(window: DashboardMainWindow) -> tuple[object, ...]:
    """Compute a value-based signature of active sessions, plugin targets, and service actions."""
    sessions = getattr(window.controller, "_protocol_sessions", {})
    sess_sig = tuple(
        (
            str(sid),
            id(entry[0]),
            bool(getattr(entry[0], "is_open", False)),
            bool(getattr(getattr(entry[0], "connection", None), "is_open", False)),
        )
        for sid, entry in sessions.items()
    )
    diag_targets = tuple(
        (
            t.target_id,
            t.name,
            t.protocol_id,
            t.transport_hint,
            bool(t.supports_clear),
            bool(t.supports_freeze_frame),
            int(t.order),
        )
        for t in window.plugin_host.diagnostics.diagnostic_targets()
    )
    svc_actions = tuple(
        (
            spec.action_id,
            spec.name,
            spec.target_id,
            spec.category,
            spec.description,
            bool(spec.commits_nvm),
            spec.safety_warning,
            len(spec.parameters),
        )
        for _prov, spec in window.plugin_host.service_actions.all_actions()
    )
    plugin_sig = tuple(
        (
            rec.plugin_id,
            rec.state,
            rec.manifest.version if rec.manifest is not None else "",
        )
        for rec in window.plugin_host.statuses()
    )
    return (
        sess_sig,
        diag_targets,
        svc_actions,
        plugin_sig,
        window.controller.player is not None,
    )


def sync_open_diagnostic_sessions(window: DashboardMainWindow) -> None:
    """Refresh session/target lists in open idle modeless diagnostic dialogs on state changes."""
    dtc_dlg = getattr(window, "_active_dtc_dialog", None)
    ecu_dlg = getattr(window, "_active_ecu_tools_dialog", None)
    svc_dlg = getattr(window, "_active_service_functions_dialog", None)
    if dtc_dlg is None and ecu_dlg is None and svc_dlg is None:
        window._last_diag_dialog_session_sig = None  # noqa: SLF001
        return
    sig = diagnostic_session_sig(window)
    if sig == window._last_diag_dialog_session_sig:  # noqa: SLF001
        return
    window._last_diag_dialog_session_sig = sig  # noqa: SLF001
    for attr_name in ("_active_dtc_dialog", "_active_ecu_tools_dialog"):
        dlg = getattr(window, attr_name, None)
        if dlg is None:
            continue
        try:
            refresh_fn = getattr(dlg, "refresh_sessions", None)
            if callable(refresh_fn):
                refresh_fn()
        except RuntimeError:
            setattr(window, attr_name, None)
    if svc_dlg is not None:
        try:
            refresh_fn = getattr(svc_dlg, "refresh_actions", None)
            if callable(refresh_fn):
                refresh_fn()
        except RuntimeError:
            window._active_service_functions_dialog = None  # noqa: SLF001


def sync_open_settings_update_preferences(
    window: DashboardMainWindow,
    *,
    auto_check_updates: bool,
    update_channel: str,
    skipped_version: str,
) -> None:
    """Sync update preference changes from Software Updates into an open Settings dialog."""
    dlg = getattr(window, "_active_settings_dialog", None)
    if dlg is None:
        return
    try:
        sync_fn = getattr(dlg, "sync_update_preferences", None)
        if callable(sync_fn):
            sync_fn(
                auto_check_updates=bool(auto_check_updates),
                update_channel=update_channel,
                skipped_version=skipped_version,
            )
    except RuntimeError:
        window._active_settings_dialog = None  # noqa: SLF001


def prepare_settings_for_modal_parent(
    window: DashboardMainWindow,
    section: str | int | None,
) -> bool:
    """Handle an existing Settings dialog when opened from a modal parent (e.g. ECU Flasher).

    Returns True if an already-modal Settings dialog was revealed and no new dialog is needed.
    """
    existing = getattr(window, "_active_settings_dialog", None)
    if existing is None:
        return False
    try:
        is_modal_fn = getattr(existing, "isModal", None)
        if callable(is_modal_fn) and is_modal_fn():
            return reveal_singleton_dialog(
                window,
                "_active_settings_dialog",
                before_raise=lambda d: _select_settings_section(d, section),
            )
        # Background non-modal Settings cannot receive input above a modal dialog; close it cleanly.
        existing.reject()
    except RuntimeError:
        pass
    if getattr(window, "_active_settings_dialog", None) is existing:
        window._active_settings_dialog = None  # noqa: SLF001
    return False


def _select_settings_section(dlg: Any, section: str | int | None) -> None:  # noqa: ANN401
    if isinstance(section, int):
        dlg.select_section(section)
    elif isinstance(section, str) and section.strip():
        dlg.select_section_by_key(section)


def _call_optional(obj: Any, method_name: str) -> None:  # noqa: ANN401
    fn = getattr(obj, method_name, None)
    if callable(fn):
        with contextlib.suppress(RuntimeError):
            fn()


def _teardown_single_modeless_dialog(dlg: Any) -> None:  # noqa: ANN401
    if hasattr(dlg, "_committed") and hasattr(dlg, "result_value"):
        with contextlib.suppress(RuntimeError):
            dlg._committed = True  # noqa: SLF001
    _call_optional(dlg, "cancel_active_operation")
    runner = getattr(dlg, "runner", None)
    cancel_starts = getattr(runner, "cancel_pending_starts", None)
    if callable(cancel_starts):
        with contextlib.suppress(Exception):
            cancel_starts()
    _call_optional(dlg, "_cleanup")
    _call_optional(dlg, "_teardown_on_close")
    if isinstance(dlg, QDialog):
        with contextlib.suppress(RuntimeError):
            QDialog.reject(dlg)
    else:
        _call_optional(dlg, "close")
    _call_optional(dlg, "deleteLater")


def close_modeless_tool_dialogs(window: DashboardMainWindow) -> None:
    """Force-teardown all open modeless operational tool dialogs during main window shutdown."""
    for attr_name in MODELESS_DIALOG_ATTRS:
        dlg = getattr(window, attr_name, None)
        setattr(window, attr_name, None)
        if dlg is not None:
            _teardown_single_modeless_dialog(dlg)
    window._last_diag_dialog_session_sig = None  # noqa: SLF001
    if getattr(window, "_service_action_active", False):
        window._set_service_action_active(False)  # noqa: FBT003, SLF001


__all__ = [
    "MODELESS_DIALOG_ATTRS",
    "apply_general_chrome_effects",
    "build_diag_transport_kwargs",
    "build_general_settings_store_kwargs",
    "close_modeless_tool_dialogs",
    "diagnostic_session_sig",
    "finish_settings_dialog",
    "handle_open_update_singleton_guards",
    "is_modal_parent",
    "is_update_dialog_busy",
    "is_update_mutation_active",
    "prepare_settings_for_modal_parent",
    "prepare_update_for_modal_parent",
    "present_singleton_dialog",
    "reconcile_open_update_dialog_prefs",
    "reveal_singleton_dialog",
    "show_modeless_singleton",
    "sync_open_diagnostic_connection_settings",
    "sync_open_diagnostic_sessions",
    "sync_open_settings_update_preferences",
    "sync_open_update_dialog_after_settings",
    "update_dialog_safety_state",
    "update_prefs_blocker_reason",
]
