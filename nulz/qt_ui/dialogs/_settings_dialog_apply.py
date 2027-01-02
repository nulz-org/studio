"""Decoupled per-section snapshots, validation, and apply helpers for SettingsDialog."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from nulz.protocols import LoggerXmlDefinition, format_logger_xml_summary
from nulz.qt_ui.dialogs._settings_dialog_pages import (
    SettingsDialogResult,
    _display_label_for_device,
    collect_provider_options,
    resolve_connection_bitrate,
)
from nulz.qt_ui.dialogs._settings_dialog_telemetry import (
    selected_connect_mode,
    sync_logger_xml_ui,
    validate_logger_xml_input,
)
from nulz.settings import (
    DEFAULT_UI_RATE,
    normalize_log_level,
    normalize_path_str,
    normalize_sound_overrides,
    normalize_sound_scheme,
    normalize_toolbar_button_style,
    normalize_update_channel,
)
from nulz.transport import DiscoveredDevice, format_sm2_channel_label
from nulz.transport.python_can import (
    _INTERFACE_DEFAULT_CHANNELS,
    LEGACY_GS_USB_MIGRATION_ERROR,
)

if TYPE_CHECKING:
    from PySide6.QtWidgets import QWidget

    from nulz.qt_ui.dialogs.settings_dialog import SettingsDialog


@dataclass(frozen=True)
class GeneralSettingsValues:
    """Validated snapshot of non-Connection core Settings sections."""

    theme: str
    ui_scale: float
    toolbar_button_style: str
    unit_system: str
    sound_effects: bool
    sound_scheme: str
    sound_overrides: dict[str, str]
    show_fps_overlay: bool
    dock_hover_open: bool
    logs_dir: str
    record_trc: bool
    auto_check_updates: bool
    update_channel: str
    skipped_version: str
    log_level: str
    telemetry_enabled: bool = True
    logger_xml_path: str = ""
    logger_xml_def: object | None = None
    changed_fields: frozenset[str] | None = None


_UPDATE_PREF_FIELDS = frozenset({"auto_check_updates", "update_channel", "skipped_version"})
_COMPARED_GENERAL_FIELDS: tuple[str, ...] = (
    "theme",
    "ui_scale",
    "toolbar_button_style",
    "unit_system",
    "sound_effects",
    "sound_scheme",
    "sound_overrides",
    "show_fps_overlay",
    "dock_hover_open",
    "logs_dir",
    "record_trc",
    "auto_check_updates",
    "update_channel",
    "skipped_version",
    "log_level",
    "telemetry_enabled",
    "logger_xml_path",
)


@dataclass(frozen=True)
class ConnectionSettingsValues:
    """Validated or preserved Connection section values."""

    provider_id: str
    interface: str
    channel: str
    channel_label: str
    bitrate: int
    ack: bool
    demo: bool
    demo_source: str
    auto_connect: bool
    transport_options: dict[str, Any] = field(default_factory=dict)
    connect_mode: str = "can"
    connect_target_id: str = ""


InitialConnectionState = ConnectionSettingsValues


def general_settings_from_result(res: SettingsDialogResult) -> GeneralSettingsValues:
    """Extract non-Connection core settings from a confirmed SettingsDialogResult."""
    return GeneralSettingsValues(
        theme=res.theme,
        ui_scale=res.ui_scale,
        toolbar_button_style=res.toolbar_button_style,
        unit_system=res.unit_system,
        sound_effects=bool(res.sound_effects),
        sound_scheme=res.sound_scheme,
        sound_overrides=dict(res.sound_overrides),
        show_fps_overlay=res.show_fps_overlay,
        dock_hover_open=res.dock_hover_open,
        logs_dir=res.logs_dir,
        record_trc=res.record_trc,
        auto_check_updates=res.auto_check_updates,
        update_channel=res.update_channel,
        skipped_version=res.skipped_version,
        log_level=res.log_level,
        telemetry_enabled=bool(res.telemetry_enabled),
        logger_xml_path=normalize_path_str(res.logger_xml_path),
        logger_xml_def=res.logger_xml_def,
        changed_fields=res.changed_general_fields,
    )


def connection_settings_from_result(res: SettingsDialogResult) -> ConnectionSettingsValues:
    """Extract Connection section settings from a confirmed SettingsDialogResult."""
    return ConnectionSettingsValues(
        provider_id=res.provider_id,
        interface=res.interface,
        channel=res.channel,
        channel_label=res.channel_label,
        bitrate=res.bitrate,
        ack=res.ack,
        demo=res.demo,
        demo_source=res.demo_source,
        auto_connect=res.auto_connect,
        transport_options=dict(res.transport_options),
        connect_mode=res.connect_mode,
        connect_target_id=res.connect_target_id,
    )


def _canonical_options_key(opts: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    return tuple((str(k), repr(v)) for k, v in sorted(opts.items()))


def snapshot_adapter_ui(dlg: SettingsDialog) -> tuple[object, ...]:
    """Capture only the vehicle adapter controls on the Connection page."""
    cur_data = dlg._current_channel_item_data()  # noqa: SLF001
    ch_key: tuple[str, str, str] | None = None
    if isinstance(cur_data, DiscoveredDevice):
        ch_key = (cur_data.provider_id, cur_data.interface, cur_data.channel)
    return (
        dlg._selected_provider_id(),  # noqa: SLF001
        dlg._selected_interface_id(),  # noqa: SLF001
        dlg.channel_combo.currentText().strip(),
        ch_key,
        dlg.bitrate_combo.currentText().strip(),
        dlg.passive_can_check.isChecked(),
        dlg.auto_connect_check.isChecked(),
        _canonical_options_key(collect_provider_options(dlg)),
    )


def snapshot_telemetry_ui(dlg: SettingsDialog) -> tuple[object, ...]:
    """Capture only the Telemetry Source controls (demo mode and polling target)."""
    conn_mode, conn_tid = selected_connect_mode(dlg)
    return (
        dlg.demo_check.isChecked(),
        str(dlg.demo_source_combo.currentData() or "auto"),
        conn_mode,
        conn_tid,
    )


def snapshot_connection_ui(dlg: SettingsDialog) -> tuple[tuple[object, ...], tuple[object, ...]]:
    """Capture split ``(adapter, telemetry)`` UI state to detect targeted edits."""
    return (snapshot_adapter_ui(dlg), snapshot_telemetry_ui(dlg))


def collect_general_settings(dlg: SettingsDialog) -> GeneralSettingsValues:
    """Collect all non-Connection core sections (Appearance, Recording, Updates, Advanced)."""
    return GeneralSettingsValues(
        theme=dlg._selected_theme(),  # noqa: SLF001
        ui_scale=dlg._selected_scale(),  # noqa: SLF001
        toolbar_button_style=normalize_toolbar_button_style(dlg.toolbar_style_combo.currentData()),
        unit_system=str(dlg.unit_system_combo.currentData() or "metric"),
        sound_effects=dlg.sound_check.isChecked(),
        sound_scheme=normalize_sound_scheme(dlg.sound_scheme_combo.currentData()),
        sound_overrides=normalize_sound_overrides(dlg._sound_overrides),  # noqa: SLF001
        show_fps_overlay=dlg.fps_check.isChecked(),
        dock_hover_open=dlg.dock_hover_check.isChecked(),
        logs_dir=dlg.logs_dir_edit.text().strip(),
        record_trc=dlg.trc_check.isChecked(),
        auto_check_updates=dlg.auto_update_check.isChecked(),
        update_channel=normalize_update_channel(dlg.update_channel_combo.currentData()),
        skipped_version=dlg._skipped_version,  # noqa: SLF001
        log_level=normalize_log_level(dlg.log_level_combo.currentData()),
        telemetry_enabled=dlg.telemetry_check.isChecked(),
        logger_xml_path=normalize_path_str(dlg.logger_xml_path_edit.text()),
        logger_xml_def=dlg._validated_logger_xml_def,  # noqa: SLF001
    )


def default_channel_for(provider_id: str, interface: str) -> tuple[str, str]:
    if provider_id == "python-can":
        return _INTERFACE_DEFAULT_CHANNELS.get(interface, ""), ""
    if provider_id == "sm2":
        return "0", format_sm2_channel_label("0")
    if provider_id == "gs_usb":
        return "0", ""
    return "", ""


def validate_connection_inputs_quiet(
    dlg: SettingsDialog,
) -> tuple[tuple[str, str, str, str, int] | None, str, QWidget | None]:
    """Validate Connection inputs without mutating dialog navigation or error banners."""
    try:
        bitrate = resolve_connection_bitrate(dlg)
    except ValueError as error:
        return None, str(error), dlg.bitrate_combo
    provider_id = dlg._selected_provider_id()  # noqa: SLF001
    interface = dlg._selected_interface_id() or (  # noqa: SLF001
        "pcan"
        if provider_id == "python-can"
        else ("kline" if provider_id == "serial-kline" else "can")
    )
    if provider_id == "python-can" and interface == "gs_usb":
        return None, LEGACY_GS_USB_MIGRATION_ERROR, dlg.interface_combo
    if provider_id != "python-can":
        try:
            supported = dlg._transport_registry.get(provider_id).supported_interfaces()  # noqa: SLF001
        except KeyError:
            supported = ()
        if supported and interface not in supported:
            allowed = ", ".join(supported)
            return (
                None,
                (
                    f"Interface {interface!r} is not supported on {provider_id} "
                    f"(supported: {allowed})"
                ),
                dlg.interface_combo,
            )
    cur_ch_data = dlg._current_channel_item_data()  # noqa: SLF001
    if isinstance(cur_ch_data, DiscoveredDevice):
        channel = cur_ch_data.channel.strip()
        channel_label = _display_label_for_device(cur_ch_data)
    else:
        channel = dlg.channel_combo.currentText().strip()
        channel_label = format_sm2_channel_label(channel) if provider_id == "sm2" else ""
    if not channel:
        channel, channel_label = default_channel_for(provider_id, interface)
        if not channel and not dlg.demo_check.isChecked():
            return (
                None,
                f"Channel / DLL path is required for {provider_id}/{interface}",
                dlg.channel_combo,
            )
    conn_mode, conn_tid = selected_connect_mode(dlg)
    if conn_mode == "protocol" and not conn_tid and not dlg.demo_check.isChecked():
        return (
            None,
            f"No compatible ECU polling target is available for {provider_id}/{interface}",
            dlg.protocol_target_combo,
        )
    return (provider_id, interface, channel, channel_label, bitrate), "", None


def changed_general_fields(
    dlg: SettingsDialog,
    general: GeneralSettingsValues,
) -> frozenset[str]:
    """Return the subset of GeneralSettingsValues fields edited since dialog open/last persist."""
    init = dlg._initial_general_values  # noqa: SLF001
    changed = {
        name for name in _COMPARED_GENERAL_FIELDS if getattr(general, name) != getattr(init, name)
    }
    if dlg._logger_xml_touched:  # noqa: SLF001
        changed.add("logger_xml_path")
    return frozenset(changed)


def _update_prefs_blocker_reason(dlg: SettingsDialog) -> str:
    blocker_fn = getattr(dlg, "_update_prefs_blocker_provider", None)
    if not callable(blocker_fn):
        return ""
    return str(blocker_fn() or "").strip()


def _sync_initial_logger_xml_state(
    dlg: SettingsDialog,
    general: GeneralSettingsValues,
) -> None:
    dlg._initial_logger_xml_path = general.logger_xml_path  # noqa: SLF001
    dlg._initial_logger_xml_error = ""  # noqa: SLF001
    if isinstance(general.logger_xml_def, LoggerXmlDefinition):
        dlg._initial_logger_xml_summary = format_logger_xml_summary(general.logger_xml_def)  # noqa: SLF001
    elif not general.logger_xml_path:
        dlg._initial_logger_xml_summary = ""  # noqa: SLF001
    dlg._logger_xml_touched = False  # noqa: SLF001
    dlg._validated_logger_xml_def = None  # noqa: SLF001
    sync_logger_xml_ui(dlg)


def _persist_dirty_general_settings(
    dlg: SettingsDialog,
    general: GeneralSettingsValues,
) -> None:
    changed = changed_general_fields(dlg, general)
    if (changed & _UPDATE_PREF_FIELDS) and _update_prefs_blocker_reason(dlg):
        changed -= _UPDATE_PREF_FIELDS
    cb = dlg._on_persist_general_settings  # noqa: SLF001
    if not changed or cb is None:
        return
    cb(replace(general, changed_fields=changed))
    init_updates: dict[str, Any] = {name: getattr(general, name) for name in changed}
    init_updates["logger_xml_def"] = None
    dlg._initial_general_values = replace(dlg._initial_general_values, **init_updates)  # noqa: SLF001
    if "theme" in changed or "ui_scale" in changed:
        if "theme" in changed:
            dlg._initial_theme = general.theme  # noqa: SLF001
        if "ui_scale" in changed:
            dlg._initial_scale = general.ui_scale  # noqa: SLF001
        dlg._last_previewed = (dlg._initial_theme, dlg._initial_scale)  # noqa: SLF001
    if "logger_xml_path" in changed:
        _sync_initial_logger_xml_state(dlg, general)


@dataclass(frozen=True)
class _ApplyConnectionOutcome:
    values: ConnectionSettingsValues
    connection_updated: bool
    connection_modified: bool
    adapter_preserved: bool


def _persist_dirty_connection_settings(
    dlg: SettingsDialog,
    conn_values: ConnectionSettingsValues,
    *,
    adapter_preserved: bool = False,
) -> None:
    cb = dlg._on_persist_connection_settings  # noqa: SLF001
    if cb is None:
        return
    cb(conn_values)
    dlg._initial_conn_state = conn_values  # noqa: SLF001
    dlg._initial_conn_ui_snapshot = snapshot_connection_ui(dlg)  # noqa: SLF001
    if not adapter_preserved:
        dlg._initial_autoscan_populated = False  # noqa: SLF001


def run_plugin_section_phase(
    dlg: SettingsDialog,
    section_attr: str,
    widget_attr: str,
    *,
    show_error: bool,
) -> bool:
    for section, widget, tab_idx in dlg._plugin_sections_bound:  # noqa: SLF001
        section_cb = getattr(section, section_attr, None)
        widget_cb = getattr(widget, widget_attr, None)
        try:
            if callable(section_cb):
                section_cb(widget)
            elif callable(widget_cb):
                widget_cb()
        except Exception as error:  # noqa: BLE001
            if show_error:
                dlg._show_section_error(tab_idx, str(error))  # noqa: SLF001
            return False
    return True


def _check_apply_blockers(dlg: SettingsDialog) -> bool:
    blocker_fn = getattr(dlg, "_apply_blocker_provider", None)
    if callable(blocker_fn):
        blocker_reason = str(blocker_fn() or "").strip()
        if blocker_reason:
            dlg.error_label.setText(blocker_reason)
            dlg.error_label.show()
            return False
    return True


def _validate_general_before_apply(
    dlg: SettingsDialog,
) -> tuple[GeneralSettingsValues, frozenset[str]] | None:
    validated_logger_path, parsed_logger_def, logger_err = validate_logger_xml_input(dlg)
    if validated_logger_path is None:
        dlg._show_section_error(  # noqa: SLF001
            dlg._telemetry_tab_index,  # noqa: SLF001
            logger_err,
            dlg.logger_xml_path_edit,
        )
        return None
    if validated_logger_path != dlg.logger_xml_path_edit.text():
        dlg.logger_xml_path_edit.setText(validated_logger_path)
    dlg._validated_logger_xml_def = parsed_logger_def  # noqa: SLF001
    general = collect_general_settings(dlg)
    dirty_general = changed_general_fields(dlg, general)
    if dirty_general & _UPDATE_PREF_FIELDS:
        upd_blocker = _update_prefs_blocker_reason(dlg)
        if upd_blocker:
            dlg._show_section_error(dlg._updates_tab_index, upd_blocker)  # noqa: SLF001
            return None
    return general, dirty_general


def _initial_provider_matched(dlg: SettingsDialog) -> bool:
    """Return True when the dialog opened with a configured provider present in the UI."""
    raw_pid = dlg._initial_conn_state.provider_id  # noqa: SLF001
    if not raw_pid:
        return False
    if dlg.provider_combo.findData(raw_pid) >= 0:
        return True
    return (
        raw_pid == "python-can"
        and dlg._initial_conn_state.interface == "gs_usb"  # noqa: SLF001
        and dlg.provider_combo.findData("gs_usb") >= 0
    )


def _report_connection_apply_error(
    dlg: SettingsDialog,
    general: GeneralSettingsValues,
    conn_err: str,
    conn_focus: QWidget | None,
) -> None:
    _persist_dirty_general_settings(dlg, general)
    dlg._apply_plugin_sections(show_error=False)  # noqa: SLF001
    err_section = (
        dlg._telemetry_tab_index  # noqa: SLF001
        if conn_focus is getattr(dlg, "protocol_target_combo", None)
        else dlg._conn_tab_index  # noqa: SLF001
    )
    dlg._show_section_error(err_section, conn_err, conn_focus)  # noqa: SLF001


def _resolve_preserved_adapter_outcome(
    dlg: SettingsDialog,
    general: GeneralSettingsValues,
    *,
    telemetry_modified: bool,
    initial_provider_matched: bool,
) -> _ApplyConnectionOutcome | None:
    if not telemetry_modified:
        return _ApplyConnectionOutcome(
            values=dlg._initial_conn_state,  # noqa: SLF001
            connection_updated=False,
            connection_modified=False,
            adapter_preserved=True,
        )
    init_conn = dlg._initial_conn_state  # noqa: SLF001
    eff_iface = init_conn.interface or (
        "pcan"
        if init_conn.provider_id == "python-can"
        else ("kline" if init_conn.provider_id == "serial-kline" else "can")
    )
    if (
        initial_provider_matched
        and not init_conn.channel
        and not dlg.demo_check.isChecked()
        and not default_channel_for(init_conn.provider_id, eff_iface)[0]
    ):
        _report_connection_apply_error(
            dlg,
            general,
            f"Channel / DLL path is required for {init_conn.provider_id}/{eff_iface}",
            dlg.channel_combo,
        )
        return None
    conn_mode, conn_tid = selected_connect_mode(dlg)
    if conn_mode == "protocol" and not conn_tid and not dlg.demo_check.isChecked():
        provider_id = init_conn.provider_id or dlg._selected_provider_id()  # noqa: SLF001
        interface = init_conn.interface or dlg._selected_interface_id()  # noqa: SLF001
        _report_connection_apply_error(
            dlg,
            general,
            f"No compatible ECU polling target is available for {provider_id}/{interface}",
            dlg.protocol_target_combo,
        )
        return None
    conn_values = replace(
        init_conn,
        demo=dlg.demo_check.isChecked(),
        demo_source=str(dlg.demo_source_combo.currentData() or "auto"),
        connect_mode=conn_mode,
        connect_target_id=conn_tid,
    )
    return _ApplyConnectionOutcome(
        values=conn_values,
        connection_updated=True,
        connection_modified=True,
        adapter_preserved=True,
    )


def _build_validated_connection_values(
    dlg: SettingsDialog,
    conn: tuple[str, str, str, str, int],
) -> ConnectionSettingsValues:
    provider_id, interface, channel, channel_label, bitrate = conn
    conn_mode, conn_tid = selected_connect_mode(dlg)
    return ConnectionSettingsValues(
        provider_id=provider_id,
        interface=interface,
        channel=channel,
        channel_label=channel_label if provider_id in {"gs_usb", "j2534", "sm2"} else "",
        bitrate=bitrate,
        ack=not dlg.passive_can_check.isChecked(),
        demo=dlg.demo_check.isChecked(),
        demo_source=str(dlg.demo_source_combo.currentData() or "auto"),
        auto_connect=dlg.auto_connect_check.isChecked(),
        transport_options=collect_provider_options(dlg),
        connect_mode=conn_mode,
        connect_target_id=conn_tid,
    )


def _resolve_apply_connection_outcome(
    dlg: SettingsDialog,
    general: GeneralSettingsValues,
) -> _ApplyConnectionOutcome | None:
    """Resolve applied Connection values, flags, and adapter-preservation state."""
    cur_adapter, cur_telemetry = snapshot_connection_ui(dlg)
    init_adapter, init_telemetry = dlg._initial_conn_ui_snapshot  # noqa: SLF001
    adapter_modified = cur_adapter != init_adapter
    telemetry_modified = cur_telemetry != init_telemetry
    conn_tab_active = dlg.nav_list.currentRow() == dlg._conn_tab_index  # noqa: SLF001
    initial_provider_matched = _initial_provider_matched(dlg)
    initial_autoscan_populated = bool(getattr(dlg, "_initial_autoscan_populated", False))
    cur_data = dlg._current_channel_item_data()  # noqa: SLF001
    auto_confirmed = (
        conn_tab_active
        and initial_autoscan_populated
        and isinstance(cur_data, DiscoveredDevice)
        and cur_data.provider_id.strip().lower() == dlg._selected_provider_id()  # noqa: SLF001
    )
    conn_modified = adapter_modified or telemetry_modified or auto_confirmed
    preserve_initial_adapter = (
        not adapter_modified
        and not auto_confirmed
        and (
            not initial_provider_matched
            or initial_autoscan_populated
            or (not dlg._initial_conn_state.channel and not conn_tab_active)  # noqa: SLF001
        )
    )

    if preserve_initial_adapter:
        return _resolve_preserved_adapter_outcome(
            dlg,
            general,
            telemetry_modified=telemetry_modified,
            initial_provider_matched=initial_provider_matched,
        )

    conn, conn_err, conn_focus = validate_connection_inputs_quiet(dlg)
    if conn is not None:
        return _ApplyConnectionOutcome(
            values=_build_validated_connection_values(dlg, conn),
            connection_updated=True,
            connection_modified=conn_modified,
            adapter_preserved=False,
        )
    if conn_modified or conn_tab_active:
        _report_connection_apply_error(dlg, general, conn_err, conn_focus)
        return None
    return _ApplyConnectionOutcome(
        values=dlg._initial_conn_state,  # noqa: SLF001
        connection_updated=False,
        connection_modified=False,
        adapter_preserved=True,
    )


def apply_settings_dialog(dlg: SettingsDialog) -> None:
    """Apply Settings sections cleanly without unrelated Connection failures blocking saves."""
    if not _check_apply_blockers(dlg):
        return
    validated = _validate_general_before_apply(dlg)
    if validated is None:
        return
    general, dirty_general = validated
    conn_outcome = _resolve_apply_connection_outcome(dlg, general)
    if conn_outcome is None:
        return

    if not dlg._apply_plugin_sections(show_error=True):  # noqa: SLF001
        _persist_dirty_general_settings(dlg, general)
        if conn_outcome.connection_updated and conn_outcome.connection_modified:
            _persist_dirty_connection_settings(
                dlg,
                conn_outcome.values,
                adapter_preserved=conn_outcome.adapter_preserved,
            )
        return

    conn_values = conn_outcome.values
    dlg.error_label.hide()
    dlg.result_value = SettingsDialogResult(
        theme=general.theme,
        logs_dir=general.logs_dir,
        show_fps_overlay=general.show_fps_overlay,
        channel=conn_values.channel,
        can_id=dlg._initial_can_id,  # noqa: SLF001
        ack=conn_values.ack,
        demo=conn_values.demo,
        record_trc=general.record_trc,
        ui_rate=DEFAULT_UI_RATE,
        ui_scale=general.ui_scale,
        sound_effects=general.sound_effects,
        sound_scheme=general.sound_scheme,
        sound_overrides=dict(general.sound_overrides),
        provider_id=conn_values.provider_id,
        interface=conn_values.interface,
        bitrate=conn_values.bitrate,
        auto_connect=conn_values.auto_connect,
        unit_system=general.unit_system,
        auto_check_updates=general.auto_check_updates,
        update_channel=general.update_channel,
        skipped_version=general.skipped_version,
        toolbar_button_style=general.toolbar_button_style,
        dock_hover_open=general.dock_hover_open,
        channel_label=conn_values.channel_label,
        transport_options=dict(conn_values.transport_options),
        log_level=general.log_level,
        telemetry_enabled=general.telemetry_enabled,
        demo_source=conn_values.demo_source,
        connect_mode=conn_values.connect_mode,
        connect_target_id=conn_values.connect_target_id,
        connection_updated=conn_outcome.connection_updated,
        connection_modified=bool(conn_outcome.connection_modified),
        changed_general_fields=dirty_general,
        logger_xml_path=general.logger_xml_path,
        logger_xml_def=general.logger_xml_def,
    )
    dlg._committed = True  # noqa: SLF001
    dlg.accept()


__all__ = [
    "ConnectionSettingsValues",
    "GeneralSettingsValues",
    "InitialConnectionState",
    "apply_settings_dialog",
    "changed_general_fields",
    "collect_general_settings",
    "connection_settings_from_result",
    "default_channel_for",
    "general_settings_from_result",
    "run_plugin_section_phase",
    "snapshot_connection_ui",
    "validate_connection_inputs_quiet",
]
