"""System-Settings style dialog: Appearance, Connection, Recording, and Updates."""

from __future__ import annotations

import logging
import os
import sys
from typing import TYPE_CHECKING, Any, cast

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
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
from nulz.qt_ui.dialogs._settings_dialog_pages import (
    BITRATE_OPTIONS,
    SOUND_SCHEME_OPTIONS,
    TOOLBAR_STYLE_OPTIONS,
    UI_SCALE_OPTIONS,
    UNIT_SYSTEM_OPTIONS,
    UPDATE_CHANNEL_OPTIONS,
    SettingsDialogResult,
    SoundOverridesDialog,
    _display_label_for_device,
    build_appearance_page,
    build_connection_page,
    build_recording_page,
    build_updates_page,
    collect_provider_options,
    format_interface_label,
    make_sm2_channel_device,
    sync_bitrate_options_ui,
    sync_provider_options_ui,
)
from nulz.settings import (
    DEFAULT_TOOLBAR_BUTTON_STYLE,
    DEFAULT_UI_RATE,
    DEFAULT_UPDATE_CHANNEL,
    default_logs_dir,
    normalize_skipped_version,
    normalize_sound_overrides,
    normalize_sound_scheme,
    normalize_theme,
    normalize_toolbar_button_style,
    normalize_ui_scale,
    normalize_update_channel,
)
from nulz.transport import (
    DiscoveredDevice,
    TransportRegistry,
    default_transport_registry,
    format_sm2_channel_label,
)
from nulz.transport.python_can import _INTERFACE_DEFAULT_CHANNELS

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from PySide6.QtWidgets import QCheckBox, QComboBox, QFormLayout, QLineEdit, QRadioButton

    from nulz.audio import AudioCuePlayer

logger = logging.getLogger(__name__)

__all__ = [
    "BITRATE_OPTIONS",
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
    conn_capability_label: QLabel
    _conn_tab: QWidget
    _conn_form: QFormLayout
    _provider_option_widgets: dict[str, QWidget]
    _provider_option_rows: list[QWidget]
    ack_check: QCheckBox
    demo_check: QCheckBox
    auto_connect_check: QCheckBox
    logs_dir_edit: QLineEdit
    browse_logs_btn: QPushButton
    trc_check: QCheckBox
    update_channel_combo: QComboBox
    check_updates_now_btn: QPushButton
    auto_update_check: QCheckBox
    _skipped_row: QWidget
    skipped_version_label: QLabel
    clear_skipped_btn: QPushButton

    def __init__(  # noqa: PLR0913
        self,
        *,
        theme: str,
        logs_dir: str = "",
        show_fps_overlay: bool = False,
        channel: str,
        channel_label: str = "",
        can_id: int | None = None,
        ack: bool,
        demo: bool,
        record_trc: bool,
        provider_id: str = "python-can",
        interface: str = "pcan",
        bitrate: int = DEFAULT_BITRATE,
        transport_options: Mapping[str, Any] | None = None,
        auto_connect: bool = False,
        transport_registry: TransportRegistry | None = None,
        ui_rate: int = DEFAULT_UI_RATE,
        ui_scale: float = 1.0,
        unit_system: str = "metric",
        sound_effects: bool = True,
        sound_scheme: str = "system",
        sound_overrides: dict[str, str] | None = None,
        audio_player: AudioCuePlayer | None = None,
        auto_check_updates: bool = True,
        update_channel: str = DEFAULT_UPDATE_CHANNEL,
        skipped_version: str = "",
        toolbar_button_style: str = DEFAULT_TOOLBAR_BUTTON_STYLE,
        dock_hover_open: bool = False,
        on_check_updates: Callable[[], None] | None = None,
        on_preview_theme: Callable[[str], None] | None = None,
        on_preview_appearance: Callable[[str, float], None] | None = None,
        plugin_sections: Sequence[object] = (),
        initial_section: str | int | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        del ui_rate
        self.setWindowTitle("Settings")
        self.setMinimumWidth(820)
        self.setMinimumHeight(520)
        self._initial_theme = normalize_theme(theme)
        self._initial_scale = normalize_ui_scale(ui_scale)
        self._initial_can_id = int(can_id) if can_id is not None else None
        self._last_previewed: tuple[str, float] = (self._initial_theme, self._initial_scale)
        self._on_preview_theme = on_preview_theme
        self._on_preview_appearance = on_preview_appearance
        self._audio_player = audio_player
        self._sound_overrides: dict[str, str] = normalize_sound_overrides(sound_overrides or {})
        self._skipped_version: str = normalize_skipped_version(skipped_version)
        self._on_check_updates = on_check_updates
        self._transport_registry = transport_registry or default_transport_registry()
        self._discovered_devices: list[DiscoveredDevice] = []
        self._committed = False
        self.result_value: SettingsDialogResult | None = None
        self._section_indices: dict[str, int] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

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
                demo=demo,
                auto_connect=auto_connect,
            ),
            "Connection",
            "connection",
        )
        self._sync_connection_mode_ui()
        sync_provider_options_ui(self, initial_options=transport_options)
        self._add_page(
            build_recording_page(self, logs_dir=logs_dir, record_trc=record_trc),
            "Recording",
            "recording",
        )
        self._add_page(
            build_updates_page(
                self,
                update_channel=update_channel,
                auto_check_updates=auto_check_updates,
                on_check_updates=on_check_updates,
            ),
            "Updates",
            "updates",
        )

        self._mount_plugin_sections(plugin_sections)
        self._select_initial_section(initial_section)

        self.error_label = QLabel("")
        self.error_label.setProperty("role", "error")
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        root.addWidget(self.error_label)
        root.addWidget(self._build_dialog_buttons())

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
        """Refresh update controls if changed via the nested Check for Updates dialog."""
        self.auto_update_check.setChecked(bool(auto_check_updates))
        norm_ch = normalize_update_channel(update_channel)
        idx = self.update_channel_combo.findData(norm_ch)
        if idx >= 0:
            self.update_channel_combo.setCurrentIndex(idx)
        self._skipped_version = normalize_skipped_version(skipped_version)
        self._sync_skipped_version_ui()

    def _open_sound_overrides(self) -> None:
        scheme = normalize_sound_scheme(self.sound_scheme_combo.currentData())
        dlg = SoundOverridesDialog(
            scheme=scheme,
            overrides=self._sound_overrides,
            player=self._audio_player,
            parent=self,
        )
        if dlg.exec() == dlg.DialogCode.Accepted:
            self._sound_overrides = dict(dlg.result_overrides)

    def _browse_logs_dir(self) -> None:
        start = self.logs_dir_edit.text().strip() or str(default_logs_dir())
        chosen = QFileDialog.getExistingDirectory(self, "Select Recordings Folder", start)
        if chosen:
            self.logs_dir_edit.setText(chosen)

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
        chosen, _flt = QFileDialog.getOpenFileName(
            self,
            "Select J2534 PassThru DLL",
            start,
            "J2534 PassThru DLL (*.dll);;All Files (*)",
        )
        if chosen:
            norm = os.path.normpath(chosen) if sys.platform == "win32" else chosen
            with QSignalBlocker(self.channel_combo):
                self.channel_combo.setCurrentIndex(-1)
                self.channel_combo.setCurrentText(norm)

    def _sync_connection_mode_ui(self) -> None:
        pid = self._selected_provider_id()
        iface = self._selected_interface_id()
        self.browse_dll_btn.setVisible(pid == "j2534")
        le = self.channel_combo.lineEdit()
        if le is not None:
            if pid == "j2534":
                le.setPlaceholderText(r"e.g. C:\Program Files (x86)\Scanmatik\smj2534.dll")
            elif pid == "sm2":
                le.setPlaceholderText("e.g. 0 or 20:5 (USB bus:addr)")
            elif pid == "serial-kline":
                le.setPlaceholderText("e.g. COM4 or /dev/ttyUSB0")
            else:
                le.setPlaceholderText("e.g. PCAN_USBBUS1")
        live_can = False
        try:
            prov = self._transport_registry.get(pid)
            live_ifaces = prov.live_can_interfaces()
            live_can = bool(prov.capabilities.can_frames) and (
                pid == "python-can" or (bool(live_ifaces) and iface in live_ifaces)
            )
        except KeyError:
            live_can = pid == "python-can"
        self.ack_check.setEnabled(live_can)
        if not live_can:
            self.conn_capability_label.setText(
                "Note: this adapter/protocol is used by ECU Flasher and K-Line/ISO-TP tools "
                "(live CAN telemetry requires a CAN interface)."
            )
            self.conn_capability_label.show()
        else:
            self.conn_capability_label.hide()

    def _populate_interfaces_for_provider(self, *, preferred_interface: str = "") -> None:
        pid = self._selected_provider_id()
        pref = preferred_interface.strip().lower()
        prev_id = pref or self._selected_interface_id()
        if pid == "sm2" and prev_id == "iso15765":
            prev_id = "can"
        with QSignalBlocker(self.interface_combo):
            self.interface_combo.setEditable(pid == "python-can")
            self.interface_combo.clear()
            try:
                prov = self._transport_registry.get(pid)
                ifaces = prov.supported_interfaces() or prov.live_can_interfaces()
            except KeyError:
                ifaces = ("pcan",)
            if pid == "sm2":
                # SM2 flashers select hardware ISO 15765 automatically; keep Settings on bus mode.
                ifaces = tuple(i for i in ifaces if i != "iso15765")
            for name in ifaces:
                self.interface_combo.addItem(format_interface_label(pid, name), name)
            matched_idx = self.interface_combo.findData(prev_id) if prev_id else -1
            if matched_idx >= 0:
                self.interface_combo.setCurrentIndex(matched_idx)
            elif pref and pid == "python-can":
                # Preserve custom python-can backend names (e.g. ixxat, canalystii) across reopen,
                # without carrying another provider's interface across provider switches.
                self.interface_combo.addItem(pref, pref)
                self.interface_combo.setCurrentText(pref)
            elif ifaces:
                self.interface_combo.setCurrentIndex(0)

    def _on_interface_changed(self, _text: str = "") -> None:
        self._sync_connection_mode_ui()
        sync_bitrate_options_ui(self)
        pid = self._selected_provider_id()
        iface = self._selected_interface_id()
        if pid != "python-can":
            return
        default_ch = _INTERFACE_DEFAULT_CHANNELS.get(iface)
        if default_ch is None or not default_ch:
            return
        cur = self.channel_combo.currentText().strip()
        cur_data = self._current_channel_item_data()
        stale_discovered = (
            isinstance(cur_data, DiscoveredDevice)
            and bool(cur_data.interface)
            and cur_data.interface.strip().lower() != iface
        )
        known_defaults = {
            "PCAN_USBBUS1",
            "PCAN_USBBUS2",
            "PCAN_USBBUS3",
            "PCAN_USBBUS4",
            *set(_INTERFACE_DEFAULT_CHANNELS.values()),
        }
        if not cur or cur in known_defaults or stale_discovered:
            with QSignalBlocker(self.channel_combo):
                self.channel_combo.setCurrentIndex(-1)
                self.channel_combo.setCurrentText(default_ch)

    def _on_provider_changed(self) -> None:
        pid = self._selected_provider_id()
        self._discovered_devices = []
        self._populate_interfaces_for_provider()
        with QSignalBlocker(self.channel_combo):
            self.channel_combo.clear()
            if pid == "sm2":
                friendly, sm2_dev = make_sm2_channel_device(
                    "0", interface=self._selected_interface_id()
                )
                self.channel_combo.addItem(friendly, sm2_dev)
                self.channel_combo.setItemData(0, "0", role=3)
                self.channel_combo.setCurrentIndex(0)
            else:
                self.channel_combo.setCurrentText("")
        sync_bitrate_options_ui(self)
        self.scan_status_label.hide()
        self._sync_connection_mode_ui()
        sync_provider_options_ui(self)

    def _repopulate_discovered_channels(
        self,
        pid: str,
        found: list[DiscoveredDevice],
    ) -> None:
        cur_text = self.channel_combo.currentText().strip()
        cur_data = self._current_channel_item_data()
        cur_channel = cur_data.channel if isinstance(cur_data, DiscoveredDevice) else cur_text
        stale_pcan = pid != "python-can" and cur_channel.upper().startswith("PCAN_USBBUS")
        preserved_data = cur_data if isinstance(cur_data, DiscoveredDevice) else None
        with QSignalBlocker(self.channel_combo):
            self.channel_combo.clear()
            for dev in found:
                self.channel_combo.addItem(_display_label_for_device(dev), dev)
                idx = self.channel_combo.count() - 1
                tip = (
                    f"{dev.label}\n{dev.channel}"
                    if dev.channel and dev.channel not in dev.label
                    else dev.label
                )
                self.channel_combo.setItemData(idx, tip, role=3)
            matched_idx = next((i for i, d in enumerate(found) if d.channel == cur_channel), -1)
            if matched_idx >= 0:
                self.channel_combo.setCurrentIndex(matched_idx)
            elif found:
                if cur_text and not stale_pcan:
                    self.channel_combo.addItem(cur_text, preserved_data)
                self.channel_combo.setCurrentIndex(0)
            elif cur_text and not stale_pcan:
                self.channel_combo.addItem(cur_text, preserved_data)
                self.channel_combo.setCurrentText(cur_text)

    def scan_adapters(self) -> list[DiscoveredDevice]:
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
        self._repopulate_discovered_channels(pid, found)
        if self.channel_combo.currentIndex() >= 0:
            self._on_discovered_channel_selected(self.channel_combo.currentIndex())
        if found:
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
        if pid in {"j2534", "sm2"} and self._selected_interface_id():
            self._sync_connection_mode_ui()
            return
        try:
            prov = self._transport_registry.get(pid)
            supported = prov.supported_interfaces()
        except KeyError:
            supported = ()
        if not supported or dev.interface in supported or pid == "python-can":
            with QSignalBlocker(self.interface_combo):
                idx_iface = self.interface_combo.findData(dev.interface)
                if idx_iface >= 0:
                    self.interface_combo.setCurrentIndex(idx_iface)
                else:
                    self.interface_combo.setCurrentText(dev.interface)
            self._sync_connection_mode_ui()
            sync_bitrate_options_ui(self)

    def _parse_bitrate(self) -> int:
        idx = self.bitrate_combo.currentIndex()
        if idx >= 0 and self.bitrate_combo.currentText() == self.bitrate_combo.itemText(idx):
            data = self.bitrate_combo.itemData(idx)
            if isinstance(data, int) and data > 0:
                return data
        raw = self.bitrate_combo.currentText().strip()
        try:
            val = int(raw, 0)
        except ValueError as exc:
            raise ValueError(f"Invalid bitrate/baud rate: {raw!r}") from exc
        if not (1_200 <= val <= 8_000_000):
            raise ValueError(f"Bitrate/baud rate out of range (1200..8000000): {val}")
        return val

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

    def _validate_connection_inputs(self) -> tuple[str, str, str, str, int] | None:
        try:
            bitrate = self._parse_bitrate()
        except ValueError as error:
            self._show_section_error(self._conn_tab_index, str(error), self.bitrate_combo)
            return None
        provider_id = self._selected_provider_id()
        interface = self._selected_interface_id() or (
            "pcan"
            if provider_id == "python-can"
            else ("kline" if provider_id == "serial-kline" else "can")
        )
        if provider_id != "python-can":
            try:
                supported = self._transport_registry.get(provider_id).supported_interfaces()
            except KeyError:
                supported = ()
            if supported and interface not in supported:
                allowed = ", ".join(supported)
                self._show_section_error(
                    self._conn_tab_index,
                    f"Interface {interface!r} is not supported on {provider_id} "
                    f"(supported: {allowed})",
                    self.interface_combo,
                )
                return None
        cur_ch_data = self._current_channel_item_data()
        if isinstance(cur_ch_data, DiscoveredDevice):
            channel = cur_ch_data.channel.strip()
            channel_label = _display_label_for_device(cur_ch_data)
        else:
            channel = self.channel_combo.currentText().strip()
            channel_label = format_sm2_channel_label(channel) if provider_id == "sm2" else ""
        if not channel:
            if provider_id == "python-can":
                channel = _INTERFACE_DEFAULT_CHANNELS.get(interface, "")
            elif provider_id == "sm2":
                channel = "0"
                channel_label = format_sm2_channel_label(channel)
            if not channel and not self.demo_check.isChecked():
                self._show_section_error(
                    self._conn_tab_index,
                    f"Channel / DLL path is required for {provider_id}/{interface}",
                    self.channel_combo,
                )
                return None
        return provider_id, interface, channel, channel_label, bitrate

    def _apply_plugin_sections(self) -> bool:
        for section, widget, tab_idx in self._plugin_sections_bound:
            validator = getattr(section, "validate", None)
            widget_validate = getattr(widget, "validate_settings", None)
            try:
                if callable(validator):
                    validator(widget)
                elif callable(widget_validate):
                    widget_validate()
            except Exception as error:  # noqa: BLE001
                self._show_section_error(tab_idx, str(error))
                return False
        for section, widget, tab_idx in self._plugin_sections_bound:
            on_apply = getattr(section, "on_apply", None)
            widget_apply = getattr(widget, "apply_settings", None)
            try:
                if callable(on_apply):
                    on_apply(widget)
                elif callable(widget_apply):
                    widget_apply()
            except Exception as error:  # noqa: BLE001
                self._show_section_error(tab_idx, str(error))
                return False
        return True

    def _on_apply(self) -> None:
        conn = self._validate_connection_inputs()
        if conn is None or not self._apply_plugin_sections():
            return
        provider_id, interface, channel, channel_label, bitrate = conn
        self.error_label.hide()
        self.result_value = SettingsDialogResult(
            theme=self._selected_theme(),
            logs_dir=self.logs_dir_edit.text().strip(),
            show_fps_overlay=self.fps_check.isChecked(),
            channel=channel,
            can_id=self._initial_can_id,
            ack=self.ack_check.isChecked(),
            demo=self.demo_check.isChecked(),
            record_trc=self.trc_check.isChecked(),
            ui_rate=DEFAULT_UI_RATE,
            ui_scale=self._selected_scale(),
            sound_effects=self.sound_check.isChecked(),
            sound_scheme=normalize_sound_scheme(self.sound_scheme_combo.currentData()),
            sound_overrides=dict(self._sound_overrides),
            provider_id=provider_id,
            interface=interface,
            bitrate=bitrate,
            auto_connect=self.auto_connect_check.isChecked(),
            unit_system=str(self.unit_system_combo.currentData() or "metric"),
            auto_check_updates=self.auto_update_check.isChecked(),
            update_channel=normalize_update_channel(self.update_channel_combo.currentData()),
            skipped_version=self._skipped_version,
            toolbar_button_style=normalize_toolbar_button_style(
                self.toolbar_style_combo.currentData()
            ),
            dock_hover_open=self.dock_hover_check.isChecked(),
            channel_label=(
                channel_label if (interface == "gs_usb" or provider_id in {"j2534", "sm2"}) else ""
            ),
            transport_options=collect_provider_options(self),
        )
        self._committed = True
        self.accept()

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
