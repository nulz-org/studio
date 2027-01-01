"""Centralized UI identifier registration helpers for core workbench dialogs."""

from __future__ import annotations

from typing import TYPE_CHECKING

from nulz.qt_ui.ui_ids import set_ui_ids

if TYPE_CHECKING:
    from nulz.qt_ui.dialogs._dtc_clear_all_dialog import MultiModuleClearConfirmDialog
    from nulz.qt_ui.dialogs._flash_confirm_dialogs import (
        EepromWriteConfirmDialog,
        FlashConfirmDialog,
    )
    from nulz.qt_ui.dialogs.dtc_manager_dialog import DtcManagerDialog
    from nulz.qt_ui.dialogs.flash_dialog import FlashDialog
    from nulz.qt_ui.dialogs.service_functions_dialog import ServiceFunctionsDialog
    from nulz.qt_ui.dialogs.settings_dialog import SettingsDialog
    from nulz.qt_ui.dialogs.update_dialog import UpdateDialog
    from nulz.qt_ui.dialogs.widget_editor import WidgetEditorDialog


def attach_settings_ui_ids(dlg: SettingsDialog) -> None:
    """Attach stable ``ui_id`` properties to SettingsDialog controls."""
    set_ui_ids(
        [
            (dlg, "dialog.settings"),
            (dlg.nav_list, "dialog.settings.nav"),
            (dlg.pages_stack, "dialog.settings.pages"),
            (dlg.apply_btn, "dialog.settings.apply_btn"),
            (dlg.cancel_btn, "dialog.settings.cancel_btn"),
            (dlg.button_box, "dialog.settings.button_box"),
            # Appearance
            (dlg.dark_radio, "dialog.settings.dark_radio"),
            (dlg.day_radio, "dialog.settings.day_radio"),
            (dlg.ui_scale_combo, "dialog.settings.ui_scale"),
            (dlg.toolbar_style_combo, "dialog.settings.toolbar_style"),
            (dlg.unit_system_combo, "dialog.settings.unit_system"),
            (dlg.sound_scheme_combo, "dialog.settings.sound_scheme"),
            (dlg.configure_sounds_btn, "dialog.settings.configure_sounds_btn"),
            (dlg.fps_check, "dialog.settings.fps_check"),
            (dlg.dock_hover_check, "dialog.settings.dock_hover_check"),
            (dlg.sound_check, "dialog.settings.sound_check"),
            # Connection
            (dlg.provider_combo, "dialog.settings.provider"),
            (dlg.interface_combo, "dialog.settings.interface"),
            (dlg.channel_combo, "dialog.settings.channel"),
            (dlg.scan_adapters_btn, "dialog.settings.scan_adapters_btn"),
            (dlg.browse_dll_btn, "dialog.settings.browse_dll_btn"),
            (dlg.bitrate_combo, "dialog.settings.bitrate"),
            (dlg.passive_can_check, "dialog.settings.passive_can_check"),
            (dlg.auto_connect_check, "dialog.settings.auto_connect_check"),
            # Telemetry
            (dlg.source_can_radio, "dialog.settings.source_can_radio"),
            (dlg.source_protocol_radio, "dialog.settings.source_protocol_radio"),
            (dlg.protocol_target_combo, "dialog.settings.protocol_target"),
            (dlg.demo_check, "dialog.settings.demo_check"),
            (dlg.demo_source_combo, "dialog.settings.demo_source"),
            (dlg.logger_xml_path_edit, "dialog.settings.logger_xml_path"),
            (dlg.browse_logger_xml_btn, "dialog.settings.browse_logger_xml_btn"),
            (dlg.clear_logger_xml_btn, "dialog.settings.clear_logger_xml_btn"),
            (dlg.logger_xml_status_label, "dialog.settings.logger_xml_status"),
            # Recording
            (dlg.logs_dir_edit, "dialog.settings.logs_dir"),
            (dlg.browse_logs_btn, "dialog.settings.browse_logs_btn"),
            (dlg.open_recordings_dir_btn, "dialog.settings.open_recordings_dir_btn"),
            (dlg.trc_check, "dialog.settings.trc_check"),
            # Updates
            (dlg.update_channel_combo, "dialog.settings.update_channel"),
            (getattr(dlg, "check_updates_now_btn", None), "dialog.settings.check_updates_btn"),
            (dlg.auto_update_check, "dialog.settings.auto_update_check"),
            (dlg.clear_skipped_btn, "dialog.settings.clear_skipped_btn"),
            # Advanced
            (dlg.log_level_combo, "dialog.settings.log_level"),
            (dlg.app_logs_dir_edit, "dialog.settings.app_logs_dir"),
            (dlg.open_app_logs_btn, "dialog.settings.open_app_logs_btn"),
            (dlg.telemetry_check, "dialog.settings.telemetry_check"),
        ]
    )


def attach_flash_ui_ids(dlg: FlashDialog) -> None:
    """Attach stable ``ui_id`` properties to FlashDialog controls."""
    set_ui_ids(
        [
            (dlg, "dialog.flash"),
            (dlg.disconnect_bus_btn, "dialog.flash.disconnect_bus_btn"),
            (dlg.settings_btn, "dialog.flash.settings_btn"),
            (dlg.provider_combo, "dialog.flash.provider"),
            (dlg.kline_baud_combo, "dialog.flash.kline_baud"),
            (dlg.image_path_edit, "dialog.flash.image_path"),
            (dlg.image_match_label, "dialog.flash.image_match"),
            (dlg.image_match_constraint_chip, "dialog.flash.image_match.constraint_chip"),
            (dlg.browse_image_btn, "dialog.flash.browse_image_btn"),
            (dlg.view_diff_btn, "dialog.flash.view_diff_btn"),
            (dlg.fix_checksums_btn, "dialog.flash.fix_checksums_btn"),
            (dlg.identify_btn, "dialog.flash.identify_btn"),
            (dlg.read_btn, "dialog.flash.read_btn"),
            (dlg.write_btn, "dialog.flash.write_btn"),
            (dlg.recover_btn, "dialog.flash.recover_btn"),
            (dlg.read_eeprom_btn, "dialog.flash.read_eeprom_btn"),
            (dlg.write_eeprom_btn, "dialog.flash.write_eeprom_btn"),
            (dlg.reboot_ecu_btn, "dialog.flash.reboot_ecu_btn"),
            (dlg.verify_btn, "dialog.flash.verify_btn"),
            (dlg.compare_btn, "dialog.flash.compare_btn"),
            (dlg.open_readback_btn, "dialog.flash.open_readback_btn"),
            (dlg.customize_rom_btn, "dialog.flash.btn.builder"),
            (dlg.progress_bar, "dialog.flash.progress"),
            (dlg.abort_btn, "dialog.flash.abort_btn"),
            (dlg.clear_log_btn, "dialog.flash.clear_log_btn"),
            (dlg.log_box, "dialog.flash.log"),
            (dlg.close_btn, "dialog.flash.close_btn"),
        ]
    )


def attach_flash_confirm_ui_ids(dlg: FlashConfirmDialog) -> None:
    """Attach stable ``ui_id`` properties to FlashConfirmDialog controls."""
    set_ui_ids(
        [
            (dlg, "dialog.flash_confirm"),
            (dlg.recalc_btn, "dialog.flash_confirm.recalc_btn"),
            (dlg.cross_flash_label, "dialog.flash_confirm.cross_flash"),
            (dlg.mode_combo, "dialog.flash_confirm.mode"),
            (dlg.write_mode_note_label, "dialog.flash_confirm.mode_note"),
            (dlg.cancel_btn, "dialog.flash_confirm.cancel_btn"),
            (dlg.confirm_btn, "dialog.flash_confirm.confirm_btn"),
        ]
    )


def attach_eeprom_confirm_ui_ids(dlg: EepromWriteConfirmDialog) -> None:
    """Attach stable ``ui_id`` properties to EepromWriteConfirmDialog controls."""
    set_ui_ids(
        [
            (dlg, "dialog.eeprom_confirm"),
            (dlg.backup_path_edit, "dialog.eeprom_confirm.backup_path"),
            (dlg.backup_browse_btn, "dialog.eeprom_confirm.backup_browse_btn"),
            (dlg.mode_combo, "dialog.eeprom_confirm.mode"),
            (dlg.auto_reboot_checkbox, "dialog.eeprom_confirm.auto_reboot_check"),
            (dlg.cancel_btn, "dialog.eeprom_confirm.cancel_btn"),
            (dlg.confirm_btn, "dialog.eeprom_confirm.confirm_btn"),
        ]
    )


def attach_dtc_ui_ids(dlg: DtcManagerDialog) -> None:
    """Attach stable ``ui_id`` properties to DtcManagerDialog controls."""
    set_ui_ids(
        [
            (dlg, "dialog.dtc"),
            (dlg.connection_btn, "dialog.dtc.connection_btn"),
            (dlg.session_combo, "dialog.dtc.session"),
            (dlg.pending_cb, "dialog.dtc.pending_check"),
            (dlg.permanent_cb, "dialog.dtc.permanent_check"),
            (dlg.read_btn, "dialog.dtc.read_btn"),
            (dlg.freeze_btn, "dialog.dtc.freeze_btn"),
            (dlg.clear_btn, "dialog.dtc.clear_btn"),
            (dlg.dtc_table, "dialog.dtc.table"),
            (dlg.ff_table, "dialog.dtc.ff_table"),
            (dlg.clear_summary_box, "dialog.dtc.clear_summary"),
            (dlg.clear_summary_table, "dialog.dtc.clear_summary_table"),
            (dlg.clear_summary_dismiss_btn, "dialog.dtc.clear_summary_hide_btn"),
            (dlg.status_label, "dialog.dtc.status"),
        ]
    )


def attach_dtc_clear_all_ui_ids(dlg: MultiModuleClearConfirmDialog) -> None:
    """Attach stable ``ui_id`` properties to MultiModuleClearConfirmDialog controls."""
    set_ui_ids(
        [
            (dlg, "dialog.dtc_clear_all"),
            (dlg.targets_table, "dialog.dtc_clear_all.targets"),
            (dlg.select_with_dtcs_btn, "dialog.dtc_clear_all.select_with_dtcs_btn"),
            (dlg.select_all_btn, "dialog.dtc_clear_all.select_all_btn"),
            (dlg.select_none_btn, "dialog.dtc_clear_all.select_none_btn"),
            (dlg.powertrain_warning_label, "dialog.dtc_clear_all.powertrain_warning"),
            (dlg.cancel_btn, "dialog.dtc_clear_all.cancel_btn"),
            (dlg.confirm_btn, "dialog.dtc_clear_all.confirm_btn"),
        ]
    )


def attach_update_ui_ids(dlg: UpdateDialog) -> None:
    """Attach stable ``ui_id`` properties to UpdateDialog controls."""
    set_ui_ids(
        [
            (dlg, "dialog.update"),
            (dlg.channel_combo, "dialog.update.channel"),
            (dlg.auto_check_box, "dialog.update.auto_check"),
            (dlg.updates_section, "dialog.update.table_section"),
            (dlg.updates_table, "dialog.update.table"),
            (dlg.notes_browser, "dialog.update.notes"),
            (dlg.progress_bar, "dialog.update.progress"),
            (dlg.check_btn, "dialog.update.check_btn"),
            (dlg.open_page_btn, "dialog.update.open_page_btn"),
            (dlg.skip_btn, "dialog.update.skip_btn"),
            (dlg.later_btn, "dialog.update.later_btn"),
            (dlg.cancel_dl_btn, "dialog.update.cancel_dl_btn"),
            (dlg.action_btn, "dialog.update.action_btn"),
            (dlg.update_all_btn, "dialog.update.update_all_btn"),
        ]
    )


def attach_widget_editor_ui_ids(dlg: WidgetEditorDialog) -> None:
    """Attach stable ``ui_id`` properties to WidgetEditorDialog controls."""
    set_ui_ids(
        [
            (dlg, "dialog.widget_editor"),
            (dlg.type_combo, "dialog.widget_editor.type"),
            (dlg.title_edit, "dialog.widget_editor.title"),
            (dlg.search_edit, "dialog.widget_editor.search"),
            (dlg.avail_list, "dialog.widget_editor.avail_list"),
            (dlg.selected_list, "dialog.widget_editor.selected_list"),
            (dlg.color_ch_btn, "dialog.widget_editor.color_btn"),
            (dlg.options_stack, "dialog.widget_editor.options_stack"),
            (dlg.alert_mode_combo, "dialog.widget_editor.alert_mode"),
            (dlg.alerts_list, "dialog.widget_editor.alerts_list"),
            (getattr(dlg, "dup_btn", None), "dialog.widget_editor.dup_btn"),
            (getattr(dlg, "remove_btn", None), "dialog.widget_editor.remove_btn"),
            (dlg.save_btn, "dialog.widget_editor.save_btn"),
        ]
    )


def attach_service_functions_ui_ids(dlg: ServiceFunctionsDialog) -> None:
    """Attach stable ``ui_id`` properties to ServiceFunctionsDialog controls."""
    set_ui_ids(
        [
            (dlg, "dialog.service_functions"),
            (dlg.connection_btn, "dialog.service_functions.connection_btn"),
            (dlg.target_combo, "dialog.service_functions.target"),
            (dlg.category_combo, "dialog.service_functions.category"),
            (dlg.search_edit, "dialog.service_functions.search"),
            (dlg.action_list, "dialog.service_functions.action_list"),
            (dlg.preconditions_table, "dialog.service_functions.preconditions"),
            (dlg.check_btn, "dialog.service_functions.check_btn"),
            (dlg.start_btn, "dialog.service_functions.start_btn"),
            (dlg.update_btn, "dialog.service_functions.update_btn"),
            (dlg.poll_btn, "dialog.service_functions.poll_btn"),
            (dlg.stop_btn, "dialog.service_functions.stop_btn"),
            (dlg.stop_all_btn, "dialog.service_functions.stop_all_btn"),
            (dlg.values_table, "dialog.service_functions.values"),
            (dlg.status_label, "dialog.service_functions.status"),
        ]
    )
