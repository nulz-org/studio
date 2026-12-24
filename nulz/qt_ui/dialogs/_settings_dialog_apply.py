"""Decoupled per-section snapshots, validation, and apply helpers for SettingsDialog."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from nulz.qt_ui.dialogs._settings_dialog_pages import (
    SettingsDialogResult,
    _display_label_for_device,
    collect_provider_options,
    resolve_connection_bitrate,
)
from nulz.settings import (
    DEFAULT_UI_RATE,
    normalize_log_level,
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


@dataclass(frozen=True)
class InitialConnectionState:
    """Preserved initial Connection settings used when Connection is not modified."""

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


def _canonical_options_key(opts: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    return tuple((str(k), repr(v)) for k, v in sorted(opts.items()))


def snapshot_connection_ui(dlg: SettingsDialog) -> tuple[object, ...]:
    """Capture the current UI state of the Connection page to detect user edits."""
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
        dlg.demo_check.isChecked(),
        str(dlg.demo_source_combo.currentData() or "auto"),
        dlg.auto_connect_check.isChecked(),
        _canonical_options_key(collect_provider_options(dlg)),
    )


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
    return (provider_id, interface, channel, channel_label, bitrate), "", None


def _persist_dirty_general_settings(
    dlg: SettingsDialog,
    general: GeneralSettingsValues,
) -> None:
    if general == dlg._initial_general_values:  # noqa: SLF001
        return
    cb = dlg._on_persist_general_settings  # noqa: SLF001
    if cb is None:
        return
    cb(general)
    dlg._initial_general_values = general  # noqa: SLF001
    dlg._initial_theme = general.theme  # noqa: SLF001
    dlg._initial_scale = general.ui_scale  # noqa: SLF001
    dlg._last_previewed = (general.theme, general.ui_scale)  # noqa: SLF001


def apply_settings_dialog(dlg: SettingsDialog) -> None:
    """Apply Settings sections cleanly without unrelated Connection failures blocking saves."""
    general = collect_general_settings(dlg)
    conn, conn_err, conn_focus = validate_connection_inputs_quiet(dlg)
    conn_modified = snapshot_connection_ui(dlg) != dlg._initial_conn_ui_snapshot  # noqa: SLF001

    if conn is not None:
        provider_id, interface, channel, channel_label, bitrate = conn
        ack = not dlg.passive_can_check.isChecked()
        demo = dlg.demo_check.isChecked()
        demo_source = str(dlg.demo_source_combo.currentData() or "auto")
        auto_connect = dlg.auto_connect_check.isChecked()
        transport_options = collect_provider_options(dlg)
        eff_channel_label = channel_label if provider_id in {"gs_usb", "j2534", "sm2"} else ""
        connection_updated = True
    elif conn_modified:
        _persist_dirty_general_settings(dlg, general)
        dlg._show_section_error(dlg._conn_tab_index, conn_err, conn_focus)  # noqa: SLF001
        return
    else:
        init_conn = dlg._initial_conn_state  # noqa: SLF001
        provider_id = init_conn.provider_id
        interface = init_conn.interface
        channel = init_conn.channel
        eff_channel_label = init_conn.channel_label
        bitrate = init_conn.bitrate
        ack = init_conn.ack
        demo = init_conn.demo
        demo_source = init_conn.demo_source
        auto_connect = init_conn.auto_connect
        transport_options = dict(init_conn.transport_options)
        connection_updated = False

    if not dlg._apply_plugin_sections():  # noqa: SLF001
        _persist_dirty_general_settings(dlg, general)
        return

    dlg.error_label.hide()
    dlg.result_value = SettingsDialogResult(
        theme=general.theme,
        logs_dir=general.logs_dir,
        show_fps_overlay=general.show_fps_overlay,
        channel=channel,
        can_id=dlg._initial_can_id,  # noqa: SLF001
        ack=ack,
        demo=demo,
        record_trc=general.record_trc,
        ui_rate=DEFAULT_UI_RATE,
        ui_scale=general.ui_scale,
        sound_effects=general.sound_effects,
        sound_scheme=general.sound_scheme,
        sound_overrides=dict(general.sound_overrides),
        provider_id=provider_id,
        interface=interface,
        bitrate=bitrate,
        auto_connect=auto_connect,
        unit_system=general.unit_system,
        auto_check_updates=general.auto_check_updates,
        update_channel=general.update_channel,
        skipped_version=general.skipped_version,
        toolbar_button_style=general.toolbar_button_style,
        dock_hover_open=general.dock_hover_open,
        channel_label=eff_channel_label,
        transport_options=transport_options,
        log_level=general.log_level,
        demo_source=demo_source,
        connection_updated=connection_updated,
    )
    dlg._committed = True  # noqa: SLF001
    dlg.accept()


__all__ = [
    "GeneralSettingsValues",
    "InitialConnectionState",
    "apply_settings_dialog",
    "collect_general_settings",
    "default_channel_for",
    "snapshot_connection_ui",
    "validate_connection_inputs_quiet",
]
