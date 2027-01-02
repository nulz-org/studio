"""System-Settings style dialog: Appearance, Connection, Recording, Updates, and Advanced."""

from __future__ import annotations

import logging
import os
import sys
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from nulz.model import DEFAULT_BITRATE
from nulz.qt_ui.dialogs._dialog_ids import attach_settings_ui_ids
from nulz.qt_ui.dialogs._settings_dialog_apply import (
    ConnectionSettingsValues,
    GeneralSettingsValues,
    apply_settings_dialog,
    collect_general_settings,
    default_channel_for,
    run_plugin_section_phase,
    snapshot_connection_ui,
    validate_connection_inputs_quiet,
)
from nulz.qt_ui.dialogs._settings_dialog_conn import (
    handle_interface_changed,
    handle_provider_changed,
)
from nulz.qt_ui.dialogs._settings_dialog_pages import (
    BITRATE_OPTIONS,
    LOG_LEVEL_OPTIONS,
    SOUND_SCHEME_OPTIONS,
    TOOLBAR_STYLE_OPTIONS,
    UI_SCALE_OPTIONS,
    UNIT_SYSTEM_OPTIONS,
    UPDATE_CHANNEL_OPTIONS,
    SettingsDialogResult,
    SoundOverridesDialog,
    _display_label_for_device,
    build_advanced_page,
    build_appearance_page,
    build_connection_page,
    build_recording_page,
    build_updates_page,
    open_directory_in_file_manager,
    parse_can_bitrate,
    populate_interfaces_for_provider,
    provider_live_can_interfaces,
    provider_shows_backend_selector,
    repopulate_discovered_channels,
    resolve_app_logs_dir,
    sync_connection_mode_ui,
    sync_provider_options_ui,
)
from nulz.qt_ui.services import resolve_dialog_service
from nulz.settings import (
    DEFAULT_LOG_LEVEL,
    DEFAULT_TOOLBAR_BUTTON_STYLE,
    DEFAULT_UI_RATE,
    default_logs_dir,
    normalize_skipped_version,
    normalize_sound_overrides,
    normalize_sound_scheme,
    normalize_theme,
    normalize_ui_scale,
    normalize_update_channel,
)
from nulz.transport import (
    DiscoveredDevice,
    TransportRegistry,
    default_transport_registry,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from PySide6.QtWidgets import (
        QButtonGroup,
        QCheckBox,
        QComboBox,
        QFormLayout,
        QLineEdit,
        QRadioButton,
    )

    from nulz.audio import AudioCuePlayer
    from nulz.diagnostics import DiagnosticTargetSpec
    from nulz.protocols import LoggerXmlDefinition
    from nulz.qt_ui.services import DialogService

logger = logging.getLogger(__name__)

__all__ = [
    "BITRATE_OPTIONS",
    "LOG_LEVEL_OPTIONS",
    "SOUND_SCHEME_OPTIONS",
    "TOOLBAR_STYLE_OPTIONS",
    "UI_SCALE_OPTIONS",
    "UNIT_SYSTEM_OPTIONS",
    "UPDATE_CHANNEL_OPTIONS",
    "SettingsDialog",
    "SettingsDialogResult",
    "SoundOverridesDialog",
    "_display_label_for_device",
]


class SettingsDialog(QDialog):
    """Two-pane System-Settings style dialog (QListWidget + QStackedWidget)."""

    dark_radio: QRadioButton
    day_radio: QRadioButton
    ui_scale_combo: QComboBox
    toolbar_style_combo: QComboBox
    unit_system_combo: QComboBox
    sound_scheme_combo: QComboBox
    configure_sounds_btn: QPushButton
    fps_check: QCheckBox
    dock_hover_check: QCheckBox
    sound_check: QCheckBox
    provider_combo: QComboBox
    interface_combo: QComboBox
    channel_combo: QComboBox
    scan_adapters_btn: QPushButton
    browse_dll_btn: QPushButton
    scan_status_label: QLabel
    bitrate_combo: QComboBox
    _conn_tab: QWidget
    _conn_form: QFormLayout
    _provider_option_widgets: dict[str, QWidget]
    _provider_option_rows: list[QWidget]
    passive_can_check: QCheckBox
    auto_connect_check: QCheckBox
    _telemetry_source_group: QButtonGroup
    source_can_radio: QRadioButton
    source_protocol_radio: QRadioButton
    source_demo_radio: QRadioButton
    _can_stream_hint_label: QLabel
    _protocol_target_box: QWidget
    protocol_target_combo: QComboBox
    protocol_target_hint_label: QLabel
    demo_check: QRadioButton
    _demo_source_box: QWidget
    demo_source_combo: QComboBox
    logger_xml_path_edit: QLineEdit
    browse_logger_xml_btn: QPushButton
    clear_logger_xml_btn: QPushButton
    logger_xml_status_label: QLabel
    logs_dir_edit: QLineEdit
    browse_logs_btn: QPushButton
    open_recordings_dir_btn: QPushButton
    trc_check: QCheckBox
    log_level_combo: QComboBox
    app_logs_dir_edit: QLineEdit
    open_app_logs_btn: QPushButton
    telemetry_check: QCheckBox
    update_channel_combo: QComboBox
    check_updates_now_btn: QPushButton
    auto_update_check: QCheckBox
    _skipped_row: QWidget
    skipped_version_label: QLabel
    clear_skipped_btn: QPushButton
    _initial_provider: str
    _initial_bitrate: int
    _initial_connect_mode: str
    _initial_connect_target_id: str
    _preferred_telemetry_mode: str
    _preferred_connect_target_id: str
    _initial_logger_xml_path: str
    _initial_logger_xml_summary: str
    _initial_logger_xml_error: str
    _logger_xml_start_dir: str
    _logger_xml_touched: bool
    _validated_logger_xml_def: LoggerXmlDefinition | None
    _live_polling_targets: tuple[DiagnosticTargetSpec, ...]
    _validate_protocol_target: (
        Callable[[DiagnosticTargetSpec, str, str], tuple[bool, str, str]] | None
    )

    def __init__(  # noqa: PLR0913
        self,
        *,
        theme: str,
        logs_dir: str = "",
        log_level: str = DEFAULT_LOG_LEVEL,
        telemetry_enabled: bool = True,
        app_logs_dir: str | Path | None = None,
        show_fps_overlay: bool = False,
        channel: str,
        channel_label: str = "",
        can_id: int | None = None,
        ack: bool,
        demo: bool,
        demo_source: str = "auto",
        demo_source_options: Sequence[tuple[str, str]] = (),
        record_trc: bool,
        provider_id: str = "python-can",
        interface: str = "pcan",
        bitrate: int = DEFAULT_BITRATE,
        transport_options: Mapping[str, Any] | None = None,
        auto_connect: bool = False,
        connect_mode: str = "can",
        connect_target_id: str = "",
        logger_xml_path: str = "",
        logger_xml_summary: str = "",
        logger_xml_error: str = "",
        logger_xml_start_dir: str = "",
        live_polling_targets: Sequence[DiagnosticTargetSpec] = (),
        validate_protocol_target: (
            Callable[[DiagnosticTargetSpec, str, str], tuple[bool, str, str]] | None
        ) = None,
        transport_registry: TransportRegistry | None = None,
        ui_rate: int = DEFAULT_UI_RATE,
        ui_scale: float = 1.0,
        unit_system: str = "metric",
        sound_effects: bool = True,
        sound_scheme: str = "system",
        sound_overrides: dict[str, str] | None = None,
        audio_player: AudioCuePlayer | None = None,
        auto_check_updates: bool = True,
        update_channel: str | None = None,
        skipped_version: str = "",
        toolbar_button_style: str = DEFAULT_TOOLBAR_BUTTON_STYLE,
        dock_hover_open: bool = False,
        on_check_updates: Callable[[], None] | None = None,
        on_preview_theme: Callable[[str], None] | None = None,
        on_preview_appearance: Callable[[str, float], None] | None = None,
        on_persist_sound_settings: Callable[[bool, str, dict[str, str]], None] | None = None,
        on_persist_general_settings: Callable[[GeneralSettingsValues], None] | None = None,
        on_persist_connection_settings: Callable[[ConnectionSettingsValues], None] | None = None,
        apply_blocker_provider: Callable[[], str] | None = None,
        update_prefs_blocker_provider: Callable[[], str] | None = None,
        plugin_sections: Sequence[object] = (),
        initial_section: str | int | None = None,
        dialogs: DialogService | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._dialogs = dialogs
        del ui_rate
        self.setWindowTitle("Settings")
        self.setMinimumWidth(820)
        self.setMinimumHeight(560)
        self._initial_theme = normalize_theme(theme)
        self._initial_scale = normalize_ui_scale(ui_scale)
        self._initial_can_id = int(can_id) if can_id is not None else None
        self._last_previewed: tuple[str, float] = (self._initial_theme, self._initial_scale)
        self._on_preview_theme = on_preview_theme
        self._on_preview_appearance = on_preview_appearance
        self._on_persist_sound_settings = on_persist_sound_settings
        self._on_persist_general_settings = on_persist_general_settings
        self._on_persist_connection_settings = on_persist_connection_settings
        self._apply_blocker_provider = apply_blocker_provider
        self._update_prefs_blocker_provider = update_prefs_blocker_provider
        self._audio_player = audio_player
        self._sound_overrides: dict[str, str] = normalize_sound_overrides(sound_overrides or {})
        self._skipped_version: str = normalize_skipped_version(skipped_version)
        self._app_logs_dir: Path = resolve_app_logs_dir(app_logs_dir)
        self._on_check_updates = on_check_updates
        self._transport_registry = transport_registry or default_transport_registry()
        from nulz.qt_ui.dialogs._settings_dialog_telemetry import (  # noqa: PLC0415
            build_telemetry_page,
            init_telemetry_options,
        )

        init_telemetry_options(
            self,
            connect_mode=connect_mode,
            connect_target_id=connect_target_id,
            live_polling_targets=live_polling_targets,
            validate_protocol_target=validate_protocol_target,
            logger_xml_path=logger_xml_path,
            logger_xml_summary=logger_xml_summary,
            logger_xml_error=logger_xml_error,
            logger_xml_start_dir=logger_xml_start_dir,
        )
        self._discovered_devices: list[DiscoveredDevice] = []
        self._committed = False
        self.result_value: SettingsDialogResult | None = None
        self._section_indices: dict[str, int] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)
        self._build_nav_and_stack(root)

        self._add_page(
            build_appearance_page(
                self,
                toolbar_button_style=toolbar_button_style,
                unit_system=unit_system,
                sound_scheme=sound_scheme,
                show_fps_overlay=show_fps_overlay,
                dock_hover_open=dock_hover_open,
                sound_effects=sound_effects,
            ),
            "Appearance",
            "appearance",
        )
        self._conn_tab_index = self._add_page(
            build_connection_page(
                self,
                provider_id=provider_id,
                interface=interface,
                channel=channel,
                channel_label=channel_label,
                bitrate=bitrate,
                ack=ack,
                auto_connect=auto_connect,
            ),
            "Connection",
            "connection",
        )
        self._telemetry_tab_index = self._add_page(
            build_telemetry_page(
                self,
                connect_mode=self._initial_connect_mode,
                demo=demo,
                demo_source=demo_source,
                demo_source_options=demo_source_options,
            ),
            "Telemetry",
            "telemetry",
        )
        self._sync_connection_mode_ui()
        sync_provider_options_ui(self, initial_options=transport_options)
        self._rec_tab_index = self._add_page(
            build_recording_page(self, logs_dir=logs_dir, record_trc=record_trc),
            "Recording",
            "recording",
        )
        self._updates_tab_index = self._add_page(
            build_updates_page(
                self,
                update_channel=update_channel,
                auto_check_updates=auto_check_updates,
                on_check_updates=on_check_updates,
            ),
            "Updates",
            "updates",
        )
        self._adv_tab_index = self._add_page(
            build_advanced_page(
                self,
                log_level=log_level,
                app_logs_dir=self._app_logs_dir,
                telemetry_enabled=telemetry_enabled,
            ),
            "Advanced",
            "advanced",
        )

        self._mount_plugin_sections(plugin_sections)
        self._select_initial_section(initial_section)
        self._build_footer(root)
        self._initial_autoscan_populated = False
        if self.nav_list.currentRow() == self._conn_tab_index and not channel.strip():
            self._auto_scan_selected_provider()
            self._initial_autoscan_populated = isinstance(
                self._current_channel_item_data(), DiscoveredDevice
            )
        self._capture_initial_section_state(
            provider_id=provider_id,
            interface=interface,
            channel=channel,
            channel_label=channel_label,
            bitrate=bitrate,
            ack=ack,
            demo=demo,
            demo_source=demo_source,
            auto_connect=auto_connect,
            transport_options=transport_options,
        )

    def _build_nav_and_stack(self, root: QVBoxLayout) -> None:
        body = QHBoxLayout()
        body.setSpacing(14)
        self.nav_list = QListWidget(self)
        self.nav_list.setObjectName("SettingsNavList")
        self.nav_list.setSpacing(1)
        self.nav_list.setFixedWidth(148)
        self.pages_stack = QStackedWidget(self)
        self.nav_list.currentRowChanged.connect(self.pages_stack.setCurrentIndex)
        body.addWidget(self.nav_list)
        body.addWidget(self.pages_stack, 1)
        root.addLayout(body, 1)

    def _build_footer(self, root: QVBoxLayout) -> None:
        self.error_label = QLabel("")
        self.error_label.setProperty("role", "error")
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        root.addWidget(self.error_label)
        root.addWidget(self._build_dialog_buttons())

    def _capture_initial_section_state(  # noqa: PLR0913
        self,
        *,
        provider_id: str,
        interface: str,
        channel: str,
        channel_label: str,
        bitrate: int,
        ack: bool,
        demo: bool,
        demo_source: str,
        auto_connect: bool,
        transport_options: Mapping[str, Any] | None,
    ) -> None:
        self._initial_conn_state = ConnectionSettingsValues(
            provider_id=provider_id.strip().lower(),
            interface=(interface or "").strip().lower(),
            channel=channel.strip(),
            channel_label=channel_label.strip(),
            bitrate=int(bitrate or DEFAULT_BITRATE),
            ack=bool(ack),
            demo=bool(demo),
            demo_source=str(demo_source or "auto").strip().lower() or "auto",
            auto_connect=bool(auto_connect),
            transport_options=dict(transport_options or {}),
            connect_mode=self._initial_connect_mode,
            connect_target_id=self._initial_connect_target_id,
        )
        self._initial_conn_ui_snapshot = snapshot_connection_ui(self)
        self._initial_general_values = collect_general_settings(self)

    def _add_page(self, widget: QWidget, title: str, key: str = "") -> int:
        idx = self.pages_stack.addWidget(widget)
        self.nav_list.addItem(QListWidgetItem(title))
        if key:
            self._section_indices[key.strip().lower()] = idx
        return idx

    def _mount_plugin_sections(self, plugin_sections: Sequence[object]) -> None:
        self.plugin_section_widgets: dict[str, QWidget] = {}
        self._plugin_sections_bound: list[tuple[object, QWidget, int]] = []
        for section in plugin_sections:
            factory = getattr(section, "factory", None)
            if not callable(factory):
                continue
            try:
                widget = factory(self.pages_stack)
            except Exception:
                logger.debug("Plugin settings section factory failed", exc_info=True)
                continue
            if isinstance(widget, QWidget):
                sec_id = str(getattr(section, "section_id", ""))
                tab_idx = self._add_page(
                    widget,
                    str(getattr(section, "title", sec_id)),
                    sec_id,
                )
                self.plugin_section_widgets[sec_id] = widget
                self._plugin_sections_bound.append((section, widget, tab_idx))

    def _select_initial_section(self, initial_section: str | int | None) -> None:
        if isinstance(initial_section, int):
            self.select_section(initial_section)
        elif isinstance(initial_section, str) and initial_section.strip():
            if not self.select_section_by_key(initial_section):
                self.nav_list.setCurrentRow(0)
        else:
            self.nav_list.setCurrentRow(0)

    def _build_dialog_buttons(self) -> QDialogButtonBox:
        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Cancel | QDialogButtonBox.StandardButton.Ok,
            self,
        )
        self.cancel_btn = cast(
            "QPushButton | None", self.button_box.button(QDialogButtonBox.StandardButton.Cancel)
        )
        self.apply_btn = cast(
            "QPushButton | None", self.button_box.button(QDialogButtonBox.StandardButton.Ok)
        )
        if self.apply_btn is not None:
            self.apply_btn.setText("Apply")
            self.apply_btn.setDefault(True)
            self.apply_btn.clicked.connect(self._on_apply)
        if self.cancel_btn is not None:
            self.cancel_btn.clicked.connect(self.reject)
        attach_settings_ui_ids(self)
        return self.button_box

    def _sync_sound_controls(self) -> None:
        enabled = self.sound_check.isChecked()
        self.sound_scheme_combo.setEnabled(enabled)
        self.configure_sounds_btn.setEnabled(enabled)

    def _sync_skipped_version_ui(self) -> None:
        if self._skipped_version:
            self.skipped_version_label.setText(f"Skipped version: v{self._skipped_version}")
            self._skipped_row.show()
        else:
            self.skipped_version_label.setText("")
            self._skipped_row.hide()

    def _clear_skipped_version(self) -> None:
        self._skipped_version = ""
        self._sync_skipped_version_ui()

    def current_update_preferences(self) -> tuple[bool, str, str]:
        """Return the currently edited (possibly unapplied) update preferences."""
        return (
            self.auto_update_check.isChecked(),
            normalize_update_channel(self.update_channel_combo.currentData()),
            self._skipped_version,
        )

    def sync_update_preferences(
        self,
        *,
        auto_check_updates: bool,
        update_channel: str,
        skipped_version: str,
    ) -> None:
        """Refresh untouched update controls when changed via Software Updates."""
        init = self._initial_general_values
        new_auto = bool(auto_check_updates)
        norm_ch = normalize_update_channel(update_channel)
        norm_skip = normalize_skipped_version(skipped_version)
        cur_auto, cur_ch, cur_skip = self.current_update_preferences()
        updated: dict[str, Any] = {}
        if cur_auto == init.auto_check_updates:
            self.auto_update_check.setChecked(new_auto)
            updated["auto_check_updates"] = new_auto
        if cur_ch == init.update_channel:
            idx = self.update_channel_combo.findData(norm_ch)
            if idx >= 0:
                self.update_channel_combo.setCurrentIndex(idx)
            updated["update_channel"] = norm_ch
        if cur_skip == init.skipped_version:
            self._skipped_version = norm_skip
            self._sync_skipped_version_ui()
            updated["skipped_version"] = norm_skip
        if updated:
            self._initial_general_values = replace(init, **updated)

    def _open_sound_overrides(self) -> None:
        scheme = normalize_sound_scheme(self.sound_scheme_combo.currentData())
        dlg = SoundOverridesDialog(
            scheme=scheme,
            overrides=self._sound_overrides,
            player=self._audio_player,
            parent=self,
        )
        if dlg.exec() == dlg.DialogCode.Accepted:
            self.commit_sound_overrides(dlg.result_overrides)

    def commit_sound_overrides(self, overrides: Mapping[str, str]) -> None:
        """Adopt confirmed per-event sound overrides, sync AudioCuePlayer, and persist."""
        cleaned = normalize_sound_overrides(overrides)
        self._sound_overrides = dict(cleaned)
        base_enabled = self._initial_general_values.sound_effects
        base_scheme = self._initial_general_values.sound_scheme
        if self._audio_player is not None:
            self._audio_player.configure(
                enabled=base_enabled,
                scheme=base_scheme,
                overrides=cleaned,
            )
        if self._on_persist_sound_settings is not None:
            self._on_persist_sound_settings(base_enabled, base_scheme, dict(cleaned))
        self._initial_general_values = replace(
            self._initial_general_values,
            sound_overrides=dict(cleaned),
        )

    def _browse_logs_dir(self) -> None:
        start = self.logs_dir_edit.text().strip() or str(default_logs_dir())
        chosen = resolve_dialog_service(self, self._dialogs).select_directory(
            self, "Select Recordings Folder", start
        )
        if chosen:
            self.logs_dir_edit.setText(chosen)

    def _open_recordings_dir(self) -> bool:
        raw = self.logs_dir_edit.text().strip()
        target = Path(raw) if raw else default_logs_dir()
        return open_directory_in_file_manager(self, target, section_idx=self._rec_tab_index)

    def _open_app_logs_dir(self) -> bool:
        return open_directory_in_file_manager(
            self,
            self._app_logs_dir,
            section_idx=self._adv_tab_index,
        )

    def _selected_theme(self) -> str:
        return "day" if self.day_radio.isChecked() else "dark"

    def _selected_scale(self) -> float:
        return normalize_ui_scale(self.ui_scale_combo.currentData())

    def _preview_appearance(self) -> None:
        theme = self._selected_theme()
        scale = self._selected_scale()
        if (theme, scale) == self._last_previewed:
            return
        self._last_previewed = (theme, scale)
        if self._on_preview_appearance is not None:
            self._on_preview_appearance(theme, scale)
        elif self._on_preview_theme is not None:
            self._on_preview_theme(theme)

    def _selected_provider_id(self) -> str:
        val = self.provider_combo.currentData()
        return str(val).strip().lower() if val else "python-can"

    def _selected_interface_id(self) -> str:
        idx = self.interface_combo.currentIndex()
        if not self.interface_combo.isEditable():
            data = self.interface_combo.itemData(idx) if idx >= 0 else None
            if data:
                return str(data).strip().lower()
        elif idx >= 0 and self.interface_combo.itemText(idx) == self.interface_combo.currentText():
            data = self.interface_combo.itemData(idx)
            if data:
                return str(data).strip().lower()
        return self.interface_combo.currentText().strip().lower()

    def _current_channel_item_data(self) -> object:
        cur_idx = self.channel_combo.currentIndex()
        if (
            cur_idx >= 0
            and self.channel_combo.itemText(cur_idx) == self.channel_combo.currentText()
        ):
            return self.channel_combo.itemData(cur_idx)
        return None

    def _browse_j2534_dll(self) -> None:
        cur_data = self._current_channel_item_data()
        start = (
            cur_data.channel
            if isinstance(cur_data, DiscoveredDevice)
            else self.channel_combo.currentText().strip()
        )
        chosen, _flt = resolve_dialog_service(self, self._dialogs).open_file(
            self, "Select J2534 PassThru DLL", start, "J2534 PassThru DLL (*.dll);;All Files (*)"
        )
        if chosen:
            norm = os.path.normpath(chosen) if sys.platform == "win32" else chosen
            with QSignalBlocker(self.channel_combo):
                self.channel_combo.setCurrentIndex(-1)
                self.channel_combo.setCurrentText(norm)

    def _sync_connection_mode_ui(self) -> None:
        sync_connection_mode_ui(self)

    def _populate_interfaces_for_provider(self, *, preferred_interface: str = "") -> None:
        populate_interfaces_for_provider(self, preferred_interface=preferred_interface)

    def _on_interface_changed(self, _text: str = "") -> None:
        handle_interface_changed(self)

    def _on_provider_changed(self) -> None:
        handle_provider_changed(self)

    def _auto_scan_selected_provider(self) -> None:
        pid = self._selected_provider_id()
        try:
            avail, _detail = self._transport_registry.get(pid).is_available()
        except Exception:  # noqa: BLE001
            return
        if avail:
            self.scan_adapters(auto=True)

    def scan_adapters(self, *, auto: bool = False) -> list[DiscoveredDevice]:
        """Discover adapters for the currently selected TransportProvider and populate channels."""
        pid = self._selected_provider_id()
        app = QApplication.instance()
        if app is not None:
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            prov = self._transport_registry.get(pid)
            found = list(prov.discover())
        except Exception as exc:  # noqa: BLE001
            self._discovered_devices = []
            self.scan_status_label.setText(f"Discovery failed: {exc}")
            self.scan_status_label.show()
            return []
        finally:
            if app is not None:
                QApplication.restoreOverrideCursor()

        self._discovered_devices = found
        virtual_only_auto = (
            auto
            and pid == "python-can"
            and bool(found)
            and all(d.interface.strip().lower() == "virtual" for d in found)
        )
        repopulate_discovered_channels(self, pid, found, auto_select=not virtual_only_auto)
        if self.channel_combo.currentIndex() >= 0:
            self._on_discovered_channel_selected(self.channel_combo.currentIndex())
        if virtual_only_auto:
            self.scan_status_label.setText(
                f"No hardware adapters discovered for {prov.provider_id} "
                "(virtual loopback available)"
            )
        elif found:
            self.scan_status_label.setText(
                f"Discovered {len(found)} adapter(s) for {prov.provider_id}"
            )
        else:
            self.scan_status_label.setText(f"No adapters discovered for {prov.provider_id}")
        self.scan_status_label.show()
        return list(found)

    def _on_discovered_channel_selected(self, idx: int) -> None:
        if idx < 0:
            return
        dev = self.channel_combo.itemData(idx)
        if not (isinstance(dev, DiscoveredDevice) and dev.interface):
            return
        pid = self._selected_provider_id()
        if dev.provider_id != pid:
            return
        if not provider_shows_backend_selector(self):
            self._sync_connection_mode_ui()
            return
        live_ifaces = provider_live_can_interfaces(self)
        if not live_ifaces or dev.interface in live_ifaces or pid == "python-can":
            with QSignalBlocker(self.interface_combo):
                idx_iface = self.interface_combo.findData(dev.interface)
                if idx_iface >= 0:
                    self.interface_combo.setCurrentIndex(idx_iface)
                else:
                    self.interface_combo.setCurrentText(dev.interface)
            self._sync_connection_mode_ui()

    def _parse_bitrate(self) -> int:
        return parse_can_bitrate(self)

    def select_section(self, index: int) -> None:
        if 0 <= index < self.nav_list.count():
            self.nav_list.setCurrentRow(index)

    def select_section_by_key(self, key: str) -> bool:
        idx = self._section_indices.get(key.strip().lower())
        if idx is None:
            return False
        self.select_section(idx)
        return True

    def _show_section_error(
        self,
        section_idx: int,
        message: str,
        focus_widget: QWidget | None = None,
    ) -> None:
        self.select_section(section_idx)
        self.error_label.setText(message)
        self.error_label.show()
        if focus_widget is not None:
            focus_widget.setFocus()

    @staticmethod
    def _default_channel_for(provider_id: str, interface: str) -> tuple[str, str]:
        return default_channel_for(provider_id, interface)

    def _validate_connection_inputs(self) -> tuple[str, str, str, str, int] | None:
        conn, err, focus_w = validate_connection_inputs_quiet(self)
        if conn is None:
            self._show_section_error(self._conn_tab_index, err, focus_w)
        return conn

    def _apply_plugin_sections(self, *, show_error: bool = True) -> bool:
        return run_plugin_section_phase(
            self, "validate", "validate_settings", show_error=show_error
        ) and run_plugin_section_phase(self, "on_apply", "apply_settings", show_error=show_error)

    def _on_apply(self) -> None:
        apply_settings_dialog(self)

    def reject(self) -> None:
        if not self._committed and self._last_previewed != (
            self._initial_theme,
            self._initial_scale,
        ):
            self._last_previewed = (self._initial_theme, self._initial_scale)
            if self._on_preview_appearance is not None:
                self._on_preview_appearance(self._initial_theme, self._initial_scale)
            elif self._on_preview_theme is not None:
                self._on_preview_theme(self._initial_theme)
        super().reject()
