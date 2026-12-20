"""System-Settings style dialog (QListWidget + QStackedWidget): Appearance, Connection, Recording, Updates."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
import sys
from typing import Any, Callable, Sequence

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QRadioButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from nulz.audio import (
    CUE_LABELS,
    AudioCuePlayer,
    available_system_sounds,
    default_system_sound,
)
from nulz.cli import parse_standard_can_id
from nulz.model import DEFAULT_BITRATE
from nulz.qt_ui.theme import configure_form_layout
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
)

BITRATE_OPTIONS: tuple[tuple[str, int], ...] = (
    ("500 kbit/s (Standard CAN)", 500_000),
    ("250 kbit/s (CAN)", 250_000),
    ("125 kbit/s (CAN)", 125_000),
    ("1000 kbit/s (CAN)", 1_000_000),
    ("10400 baud (ISO 9141 / KWP)", 10_400),
    ("4800 baud (SSM K-Line)", 4_800),
)

UI_SCALE_OPTIONS: tuple[tuple[str, float], ...] = (
    ("100% (Default)", 1.0),
    ("110%", 1.1),
    ("115%", 1.15),
    ("125%", 1.25),
    ("140%", 1.4),
    ("150%", 1.5),
)

SOUND_SCHEME_OPTIONS: tuple[tuple[str, str], ...] = (
    ("System sounds (OS)", "system"),
    ("Synthesized tones", "synth"),
)

UNIT_SYSTEM_OPTIONS: tuple[tuple[str, str], ...] = (
    ("Metric (degC, km/h, kPa, g/s)", "metric"),
    ("Imperial (degF, mph, psi, lb/min)", "imperial"),
)

UPDATE_CHANNEL_OPTIONS: tuple[tuple[str, str], ...] = (
    ("Stable releases", "stable"),
    ("Pre-releases (beta / rc)", "prerelease"),
)

TOOLBAR_STYLE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("Icons & Text", "icon_text"),
    ("Icons Only", "icon_only"),
)


@dataclass(frozen=True)
class SettingsDialogResult:
    theme: str
    logs_dir: str
    show_fps_overlay: bool
    channel: str
    ack: bool
    demo: bool
    record_trc: bool
    can_id: int | None = None
    ui_rate: int = DEFAULT_UI_RATE
    ui_scale: float = 1.0
    sound_effects: bool = True
    sound_scheme: str = "system"
    sound_overrides: dict[str, str] = field(default_factory=dict)
    provider_id: str = "python-can"
    interface: str = "pcan"
    bitrate: int = DEFAULT_BITRATE
    auto_connect: bool = False
    unit_system: str = "metric"
    auto_check_updates: bool = True
    update_channel: str = DEFAULT_UPDATE_CHANNEL
    skipped_version: str = ""
    toolbar_button_style: str = DEFAULT_TOOLBAR_BUTTON_STYLE
    dock_hover_open: bool = False
    channel_label: str = ""


def _display_label_for_device(dev: DiscoveredDevice) -> str:
    """Return the user-facing combo label for a discovered adapter."""
    iface = (dev.interface or "").strip().lower()
    pid = (dev.provider_id or "").strip().lower()
    if iface == "gs_usb":
        raw = str(dev.label or "").strip()
        prefix = f"{dev.interface}: "
        if raw.lower().startswith(prefix.lower()):
            raw = raw[len(prefix) :].strip()
        if raw:
            return raw
    if pid == "j2534":
        raw = str(dev.label or "").strip()
        if raw.lower().startswith("j2534: "):
            raw = raw[7:].strip()
        if raw:
            return raw
    return dev.channel


class SoundOverridesDialog(QDialog):
    """Per-event sound selector with instant audio preview."""

    def __init__(
        self,
        *,
        scheme: str,
        overrides: dict[str, str],
        player: AudioCuePlayer | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Configure Sound Effects")
        self.setMinimumWidth(440)
        self._scheme = normalize_sound_scheme(scheme)
        self._player = player or AudioCuePlayer(enabled=True, scheme=self._scheme)
        self._combos: dict[str, QComboBox] = {}
        self.result_overrides: dict[str, str] = dict(overrides)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        hint = QLabel(
            "Choose a system sound, synthesized tone, or mute individual dashboard events.",
            self,
        )
        hint.setProperty("role", "muted")
        hint.setWordWrap(True)
        root.addWidget(hint)

        form = configure_form_layout(QFormLayout(), spacing=6)
        sys_sounds = available_system_sounds()
        for cue_key, cue_label in CUE_LABELS:
            row = QHBoxLayout()
            row.setSpacing(6)
            combo = QComboBox(self)
            default_label = (
                f"Default ({default_system_sound(cue_key)})"
                if self._scheme == "system"
                else "Default (Synthesized)"
            )
            combo.addItem(default_label, "")
            combo.addItem("Off (Muted)", "off")
            combo.addItem("Synthesized tone", "synth")
            for sname in sys_sounds:
                combo.addItem(sname, sname)

            cur = overrides.get(cue_key, "")
            matched = 0
            for idx in range(combo.count()):
                if str(combo.itemData(idx) or "") == cur:
                    matched = idx
                    break
            combo.setCurrentIndex(matched)
            self._combos[cue_key] = combo

            play_btn = QPushButton("Play", self)
            play_btn.setFixedWidth(54)
            play_btn.clicked.connect(
                lambda _c=False, k=cue_key, cb=combo: self._preview_cue(k, str(cb.currentData() or ""))
            )
            row.addWidget(combo, 1)
            row.addWidget(play_btn)
            form.addRow(cue_label, row)
        root.addLayout(form)

        box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.RestoreDefaults
            | QDialogButtonBox.StandardButton.Cancel
            | QDialogButtonBox.StandardButton.Ok,
            self,
        )
        reset_btn = box.button(QDialogButtonBox.StandardButton.RestoreDefaults)
        if reset_btn is not None:
            reset_btn.setText("Reset to Defaults")
            reset_btn.clicked.connect(self._reset_defaults)
        ok_btn = box.button(QDialogButtonBox.StandardButton.Ok)
        if ok_btn is not None:
            ok_btn.setDefault(True)
        box.accepted.connect(self._on_ok)
        box.rejected.connect(self.reject)
        root.addWidget(box)

    def _preview_cue(self, cue_key: str, choice: str) -> None:
        prev_scheme = self._player.scheme
        self._player.scheme = self._scheme
        try:
            self._player.play(cue_key, override_choice=choice or "default", ignore_enabled=True)
        finally:
            self._player.scheme = prev_scheme

    def _reset_defaults(self) -> None:
        for combo in self._combos.values():
            combo.setCurrentIndex(0)

    def _on_ok(self) -> None:
        out: dict[str, str] = {}
        for cue_key, combo in self._combos.items():
            val = str(combo.currentData() or "").strip()
            if val:
                out[cue_key] = val
        self.result_overrides = out
        self.accept()


class SettingsDialog(QDialog):
    """Two-pane System-Settings style dialog (QListWidget + QStackedWidget)."""

    def __init__(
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
        plugin_sections: Sequence[Any] = (),
        initial_section: str | int | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.setMinimumWidth(820)
        self.setMinimumHeight(440)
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

        def _make_section_header(title: str, parent_w: QWidget) -> QLabel:
            lbl = QLabel(title, parent_w)
            lbl.setStyleSheet("font-size: 14px; font-weight: 600; padding-bottom: 2px;")
            return lbl

        def _add_page(widget: QWidget, title: str, key: str = "") -> int:
            idx = self.pages_stack.addWidget(widget)
            self.nav_list.addItem(QListWidgetItem(title))
            if key:
                self._section_indices[key.strip().lower()] = idx
            return idx

        self._section_indices: dict[str, int] = {}

        # Page 0: Appearance & Audio
        appearance_tab = QWidget(self.pages_stack)
        app_layout = QVBoxLayout(appearance_tab)
        app_layout.setContentsMargins(6, 4, 6, 4)
        app_layout.setSpacing(10)

        app_layout.addWidget(_make_section_header("Appearance & Audio", appearance_tab))

        app_form = configure_form_layout(QFormLayout(), spacing=9)

        theme_box = QWidget(appearance_tab)
        theme_col = QVBoxLayout(theme_box)
        theme_col.setContentsMargins(0, 0, 0, 0)
        theme_col.setSpacing(4)
        self.dark_radio = QRadioButton("Dark Instrument - High-contrast console for cabin / night", theme_box)
        self.day_radio = QRadioButton("Daylight - Neutral light console for direct sunlight", theme_box)
        if self._initial_theme == "day":
            self.day_radio.setChecked(True)
        else:
            self.dark_radio.setChecked(True)
        self.dark_radio.toggled.connect(lambda checked: self._preview_appearance() if checked else None)
        self.day_radio.toggled.connect(lambda checked: self._preview_appearance() if checked else None)
        theme_col.addWidget(self.dark_radio)
        theme_col.addWidget(self.day_radio)
        app_form.addRow("Theme:", theme_box)

        self.ui_scale_combo = QComboBox(appearance_tab)
        norm_scale = self._initial_scale
        matched_idx = 0
        for idx, (lbl, val) in enumerate(UI_SCALE_OPTIONS):
            self.ui_scale_combo.addItem(lbl, val)
            if abs(val - norm_scale) < 0.01:
                matched_idx = idx
        if abs(float(self.ui_scale_combo.itemData(matched_idx)) - norm_scale) >= 0.01:
            self.ui_scale_combo.addItem(f"{int(round(norm_scale * 100))}%", norm_scale)
            matched_idx = self.ui_scale_combo.count() - 1
        self.ui_scale_combo.setCurrentIndex(matched_idx)
        self.ui_scale_combo.currentIndexChanged.connect(self._preview_appearance)
        app_form.addRow("UI Scale:", self.ui_scale_combo)

        self.toolbar_style_combo = QComboBox(appearance_tab)
        norm_tb = normalize_toolbar_button_style(toolbar_button_style)
        tb_idx = 0
        for idx, (lbl, val) in enumerate(TOOLBAR_STYLE_OPTIONS):
            self.toolbar_style_combo.addItem(lbl, val)
            if val == norm_tb:
                tb_idx = idx
        self.toolbar_style_combo.setCurrentIndex(tb_idx)
        app_form.addRow("Toolbar Style:", self.toolbar_style_combo)

        self.unit_system_combo = QComboBox(appearance_tab)
        norm_units = "imperial" if str(unit_system or "").strip().lower() == "imperial" else "metric"
        unit_idx = 0
        for idx, (lbl, val) in enumerate(UNIT_SYSTEM_OPTIONS):
            self.unit_system_combo.addItem(lbl, val)
            if val == norm_units:
                unit_idx = idx
        self.unit_system_combo.setCurrentIndex(unit_idx)
        app_form.addRow("Display Units:", self.unit_system_combo)

        sound_row = QHBoxLayout()
        sound_row.setSpacing(8)
        self.sound_scheme_combo = QComboBox(appearance_tab)
        norm_scheme = normalize_sound_scheme(sound_scheme)
        scheme_idx = 0
        for idx, (lbl, val) in enumerate(SOUND_SCHEME_OPTIONS):
            self.sound_scheme_combo.addItem(lbl, val)
            if val == norm_scheme:
                scheme_idx = idx
        self.sound_scheme_combo.setCurrentIndex(scheme_idx)
        self.configure_sounds_btn = QPushButton("Configure Sounds...", appearance_tab)
        self.configure_sounds_btn.clicked.connect(self._open_sound_overrides)
        sound_row.addWidget(self.sound_scheme_combo)
        sound_row.addWidget(self.configure_sounds_btn)
        sound_row.addStretch(1)
        app_form.addRow("Sound Pack:", sound_row)

        opts_box = QWidget(appearance_tab)
        opts_col = QVBoxLayout(opts_box)
        opts_col.setContentsMargins(0, 2, 0, 0)
        opts_col.setSpacing(6)
        self.fps_check = QCheckBox("Show FPS && frame-time overlay", opts_box)
        self.fps_check.setChecked(bool(show_fps_overlay))
        opts_col.addWidget(self.fps_check)

        self.dock_hover_check = QCheckBox("Auto-Hide side panels open on mouse hover", opts_box)
        self.dock_hover_check.setChecked(bool(dock_hover_open))
        opts_col.addWidget(self.dock_hover_check)

        self.sound_check = QCheckBox("Enable sound effects (connect, stream, record, marker, AI)", opts_box)
        self.sound_check.setChecked(bool(sound_effects))
        self.sound_check.toggled.connect(self._sync_sound_controls)
        opts_col.addWidget(self.sound_check)
        app_form.addRow("Interface:", opts_box)

        app_layout.addLayout(app_form)
        self._sync_sound_controls()
        app_layout.addStretch(1)
        _add_page(appearance_tab, "Appearance", "appearance")

        # Page 1: Connection & Protocol (memory-only for CAN/transport params)
        conn_tab = QWidget(self.pages_stack)
        conn_outer = QVBoxLayout(conn_tab)
        conn_outer.setContentsMargins(6, 4, 6, 4)
        conn_outer.setSpacing(10)
        conn_outer.addWidget(_make_section_header("Connection & Adapter", conn_tab))
        conn_hint = QLabel(
            "Single adapter configuration shared by live telemetry, diagnostics, and ECU Flasher. "
            "Transport parameters are session-only and are not persisted to disk; "
            "auto-connect on startup is saved.",
            conn_tab,
        )
        conn_hint.setProperty("role", "muted")
        conn_hint.setWordWrap(True)
        conn_outer.addWidget(conn_hint)

        form = configure_form_layout(QFormLayout(), spacing=9)

        self.provider_combo = QComboBox(conn_tab)
        self.provider_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.provider_combo.setMinimumContentsLength(24)
        init_prov = (provider_id or "python-can").strip().lower()
        matched_prov_idx = 0
        for prov in self._transport_registry.providers():
            if str(getattr(prov, "kind", "") or "").strip().lower() == "external":
                continue
            caps = getattr(prov, "capabilities", None)
            if not (
                getattr(caps, "can_frames", False)
                or getattr(caps, "kline_bytes", False)
                or getattr(caps, "isotp_native", False)
            ):
                continue
            avail, _detail = prov.is_available()
            lbl = prov.display_name if avail else f"{prov.display_name} [unavailable]"
            self.provider_combo.addItem(lbl, prov.provider_id)
            if prov.provider_id == init_prov:
                matched_prov_idx = self.provider_combo.count() - 1
        self.provider_combo.setCurrentIndex(matched_prov_idx)
        self.provider_combo.currentIndexChanged.connect(self._on_provider_changed)
        form.addRow("Adapter provider:", self.provider_combo)

        self.interface_combo = QComboBox(conn_tab)
        self.interface_combo.setEditable(True)
        form.addRow("Backend / protocol:", self.interface_combo)

        ch_row = QHBoxLayout()
        ch_row.setContentsMargins(0, 0, 0, 0)
        ch_row.setSpacing(6)
        self.channel_combo = QComboBox(conn_tab)
        self.channel_combo.setEditable(True)
        if init_prov == "python-can":
            for ch in ("PCAN_USBBUS1", "PCAN_USBBUS2", "PCAN_USBBUS3", "PCAN_USBBUS4"):
                self.channel_combo.addItem(ch)
        init_iface = (interface or "").strip().lower()
        friendly_ch = (
            channel_label.strip()
            if (init_iface == "gs_usb" or init_prov == "j2534")
            else ""
        )
        if channel and friendly_ch and friendly_ch != channel:
            init_dev = DiscoveredDevice(
                provider_id=init_prov,
                interface=init_iface or "can",
                channel=channel,
                label=(
                    f"J2534: {friendly_ch}"
                    if init_prov == "j2534"
                    else f"gs_usb: {friendly_ch}"
                ),
                protocol_hint=init_iface or "can",
            )
            self.channel_combo.addItem(friendly_ch, init_dev)
            idx_init = self.channel_combo.count() - 1
            self.channel_combo.setItemData(idx_init, channel, role=3)
            self.channel_combo.setCurrentIndex(idx_init)
        else:
            if channel and self.channel_combo.findText(channel) < 0:
                self.channel_combo.addItem(channel)
            self.channel_combo.setCurrentText(channel)
        self.channel_combo.currentIndexChanged.connect(self._on_discovered_channel_selected)
        self.scan_adapters_btn = QPushButton("Scan...", conn_tab)
        self.scan_adapters_btn.setToolTip("Discover connected adapters, J2534 PassThru DLLs (32/64-bit), and serial ports")
        self.scan_adapters_btn.clicked.connect(self.scan_adapters)
        self.browse_dll_btn = QPushButton("Browse...", conn_tab)
        self.browse_dll_btn.setToolTip("Select a J2534 PassThru DLL file manually")
        self.browse_dll_btn.clicked.connect(self._browse_j2534_dll)
        ch_row.addWidget(self.channel_combo, 1)
        ch_row.addWidget(self.scan_adapters_btn)
        ch_row.addWidget(self.browse_dll_btn)
        form.addRow("Adapter / channel:", ch_row)

        self.scan_status_label = QLabel("", conn_tab)
        self.scan_status_label.setProperty("role", "muted")
        self.scan_status_label.hide()
        form.addRow("", self.scan_status_label)

        self.bitrate_combo = QComboBox(conn_tab)
        self.bitrate_combo.setEditable(True)
        init_bitrate = int(bitrate or DEFAULT_BITRATE)
        matched_br = -1
        for idx, (blbl, bval) in enumerate(BITRATE_OPTIONS):
            self.bitrate_combo.addItem(blbl, bval)
            if bval == init_bitrate:
                matched_br = idx
        if matched_br >= 0:
            self.bitrate_combo.setCurrentIndex(matched_br)
        else:
            self.bitrate_combo.setCurrentText(str(init_bitrate))
        form.addRow("Bitrate / baud:", self.bitrate_combo)

        self.conn_capability_label = QLabel("", conn_tab)
        self.conn_capability_label.setProperty("role", "muted")
        self.conn_capability_label.setWordWrap(True)
        self.conn_capability_label.hide()
        form.addRow("", self.conn_capability_label)

        self._populate_interfaces_for_provider(preferred_interface=interface)
        self.interface_combo.currentTextChanged.connect(self._on_interface_changed)

        self.ack_check = QCheckBox("ACK \u00b7 active acknowledgement (required for control frames)", conn_tab)
        self.ack_check.setChecked(bool(ack))
        form.addRow("", self.ack_check)

        self.demo_check = QCheckBox("DEMO \u00b7 deterministic software source", conn_tab)
        self.demo_check.setChecked(bool(demo))
        form.addRow("", self.demo_check)

        self.auto_connect_check = QCheckBox(
            "Auto-connect to adapter on startup",
            conn_tab,
        )
        self.auto_connect_check.setChecked(bool(auto_connect))
        form.addRow("", self.auto_connect_check)
        conn_outer.addLayout(form)
        conn_outer.addStretch(1)
        self._conn_tab_index = _add_page(conn_tab, "Connection", "connection")
        self._sync_connection_mode_ui()

        # Page 2: Recording & Logs (persisted)
        rec_tab = QWidget(self.pages_stack)
        rec_outer = QVBoxLayout(rec_tab)
        rec_outer.setContentsMargins(6, 4, 6, 4)
        rec_outer.setSpacing(10)
        rec_outer.addWidget(_make_section_header("Recording & Logs", rec_tab))
        rec_form = configure_form_layout(QFormLayout(), spacing=9)
        dir_row = QHBoxLayout()
        dir_row.setContentsMargins(0, 0, 0, 0)
        dir_row.setSpacing(6)
        self.logs_dir_edit = QLineEdit(logs_dir, rec_tab)
        self.logs_dir_edit.setPlaceholderText(str(default_logs_dir()))
        self.logs_dir_edit.setCursorPosition(0)
        dir_row.addWidget(self.logs_dir_edit, 1)
        self.browse_logs_btn = QPushButton("Browse...", rec_tab)
        self.browse_logs_btn.clicked.connect(self._browse_logs_dir)
        dir_row.addWidget(self.browse_logs_btn)
        rec_form.addRow("Logs folder:", dir_row)

        self.trc_check = QCheckBox("TRC \u00b7 pair raw PCAN CAN trace on record", rec_tab)
        self.trc_check.setChecked(bool(record_trc))
        rec_form.addRow("", self.trc_check)
        rec_outer.addLayout(rec_form)
        rec_outer.addStretch(1)
        _add_page(rec_tab, "Recording", "recording")

        # Page 3: Updates (persisted)
        upd_tab = QWidget(self.pages_stack)
        upd_layout = QVBoxLayout(upd_tab)
        upd_layout.setContentsMargins(6, 4, 6, 4)
        upd_layout.setSpacing(10)
        upd_layout.addWidget(_make_section_header("Software Updates", upd_tab))

        upd_form = configure_form_layout(QFormLayout(), spacing=9)
        upd_row = QHBoxLayout()
        upd_row.setContentsMargins(0, 0, 0, 0)
        upd_row.setSpacing(8)
        self.update_channel_combo = QComboBox(upd_tab)
        norm_channel = normalize_update_channel(update_channel)
        ch_idx = 0
        for idx, (lbl, val) in enumerate(UPDATE_CHANNEL_OPTIONS):
            self.update_channel_combo.addItem(lbl, val)
            if val == norm_channel:
                ch_idx = idx
        self.update_channel_combo.setCurrentIndex(ch_idx)
        upd_row.addWidget(self.update_channel_combo)
        if on_check_updates is not None:
            self.check_updates_now_btn = QPushButton("Check Now...", upd_tab)
            self.check_updates_now_btn.clicked.connect(on_check_updates)
            upd_row.addWidget(self.check_updates_now_btn)
        upd_row.addStretch(1)
        upd_form.addRow("Update channel:", upd_row)

        self.auto_update_check = QCheckBox(
            "Check for updates automatically",
            upd_tab,
        )
        self.auto_update_check.setChecked(bool(auto_check_updates))
        upd_form.addRow("", self.auto_update_check)

        self._skipped_row = QWidget(upd_tab)
        skipped_layout = QHBoxLayout(self._skipped_row)
        skipped_layout.setContentsMargins(0, 0, 0, 0)
        skipped_layout.setSpacing(8)
        self.skipped_version_label = QLabel("", self._skipped_row)
        self.skipped_version_label.setProperty("role", "muted")
        self.clear_skipped_btn = QPushButton("Reset Skipped", self._skipped_row)
        self.clear_skipped_btn.clicked.connect(self._clear_skipped_version)
        skipped_layout.addWidget(self.skipped_version_label, 1)
        skipped_layout.addWidget(self.clear_skipped_btn)
        upd_form.addRow("", self._skipped_row)
        self._sync_skipped_version_ui()
        upd_layout.addLayout(upd_form)
        upd_layout.addStretch(1)
        _add_page(upd_tab, "Updates", "updates")

        self.plugin_section_widgets: dict[str, QWidget] = {}
        self._plugin_sections_bound: list[tuple[Any, QWidget, int]] = []
        for section in plugin_sections:
            factory = getattr(section, "factory", None)
            if not callable(factory):
                continue
            try:
                widget = factory(self.pages_stack)
            except Exception:
                continue
            if isinstance(widget, QWidget):
                tab_idx = _add_page(
                    widget,
                    str(getattr(section, "title", section.section_id)),
                    str(section.section_id),
                )
                self.plugin_section_widgets[str(section.section_id)] = widget
                self._plugin_sections_bound.append((section, widget, tab_idx))

        if isinstance(initial_section, int):
            self.select_section(initial_section)
        elif isinstance(initial_section, str) and initial_section.strip():
            if not self.select_section_by_key(initial_section):
                self.nav_list.setCurrentRow(0)
        else:
            self.nav_list.setCurrentRow(0)

        self.error_label = QLabel("")
        self.error_label.setProperty("role", "error")
        self.error_label.setWordWrap(True)
        self.error_label.hide()
        root.addWidget(self.error_label)

        self.button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Cancel
            | QDialogButtonBox.StandardButton.Ok,
            self,
        )
        self.cancel_btn = self.button_box.button(QDialogButtonBox.StandardButton.Cancel)
        self.apply_btn = self.button_box.button(QDialogButtonBox.StandardButton.Ok)
        assert self.cancel_btn is not None and self.apply_btn is not None
        self.apply_btn.setText("Apply")
        self.apply_btn.setDefault(True)
        self.cancel_btn.clicked.connect(self.reject)
        self.apply_btn.clicked.connect(self._on_apply)
        root.addWidget(self.button_box)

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

    def _browse_j2534_dll(self) -> None:
        cur_idx = self.channel_combo.currentIndex()
        cur_data = (
            self.channel_combo.itemData(cur_idx)
            if cur_idx >= 0 and self.channel_combo.itemText(cur_idx) == self.channel_combo.currentText()
            else None
        )
        start = cur_data.channel if isinstance(cur_data, DiscoveredDevice) else self.channel_combo.currentText().strip()
        chosen, _flt = QFileDialog.getOpenFileName(
            self,
            "Select J2534 PassThru DLL",
            start,
            "J2534 PassThru DLL (*.dll);;All Files (*)",
        )
        if chosen:
            norm = os.path.normpath(chosen) if sys.platform == "win32" else chosen
            self.channel_combo.blockSignals(True)
            self.channel_combo.setCurrentIndex(-1)
            self.channel_combo.setCurrentText(norm)
            self.channel_combo.blockSignals(False)

    def _sync_connection_mode_ui(self) -> None:
        pid = self._selected_provider_id()
        iface = self.interface_combo.currentText().strip().lower()
        self.browse_dll_btn.setVisible(pid == "j2534")
        le = self.channel_combo.lineEdit()
        if le is not None:
            if pid == "j2534":
                le.setPlaceholderText(r"e.g. C:\Program Files (x86)\Scanmatik\smj2534.dll")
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
        prev_text = (pref or self.interface_combo.currentText()).strip().lower()
        self.interface_combo.blockSignals(True)
        self.interface_combo.setEditable(pid == "python-can")
        self.interface_combo.clear()
        try:
            prov = self._transport_registry.get(pid)
            ifaces = prov.supported_interfaces() or prov.live_can_interfaces()
        except KeyError:
            ifaces = ("pcan",)
        for name in ifaces:
            self.interface_combo.addItem(name, name)
        if prev_text and prev_text in ifaces:
            self.interface_combo.setCurrentText(prev_text)
        elif pref and pid == "python-can":
            # Preserve custom python-can backend names (e.g. ixxat, canalystii) across reopen,
            # without carrying another provider's interface (such as j2534 "can") across switches.
            self.interface_combo.addItem(pref, pref)
            self.interface_combo.setCurrentText(pref)
        elif ifaces:
            self.interface_combo.setCurrentIndex(0)
        self.interface_combo.blockSignals(False)

    def _on_interface_changed(self, text: str) -> None:
        self._sync_connection_mode_ui()
        pid = self._selected_provider_id()
        iface = text.strip().lower()
        if pid == "j2534":
            try:
                cur_br = self._parse_bitrate()
            except ValueError:
                cur_br = DEFAULT_BITRATE
            if iface in ("iso9141", "iso14230") and cur_br >= 50_000:
                idx_10400 = self.bitrate_combo.findData(10_400)
                if idx_10400 >= 0:
                    self.bitrate_combo.setCurrentIndex(idx_10400)
            elif iface in ("can", "iso15765") and cur_br < 50_000:
                idx_500k = self.bitrate_combo.findData(DEFAULT_BITRATE)
                if idx_500k >= 0:
                    self.bitrate_combo.setCurrentIndex(idx_500k)
            return
        if pid != "python-can":
            return
        from nulz.transport.python_can import _INTERFACE_DEFAULT_CHANNELS

        default_ch = _INTERFACE_DEFAULT_CHANNELS.get(iface)
        if not default_ch:
            return
        cur = self.channel_combo.currentText().strip()
        cur_idx = self.channel_combo.currentIndex()
        cur_data = (
            self.channel_combo.itemData(cur_idx)
            if cur_idx >= 0 and self.channel_combo.itemText(cur_idx) == self.channel_combo.currentText()
            else None
        )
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
            self.channel_combo.blockSignals(True)
            if self.channel_combo.findText(default_ch) < 0:
                self.channel_combo.addItem(default_ch)
            self.channel_combo.setCurrentText(default_ch)
            self.channel_combo.blockSignals(False)

    def _on_provider_changed(self) -> None:
        pid = self._selected_provider_id()
        self._discovered_devices = []
        self._populate_interfaces_for_provider()
        self.channel_combo.blockSignals(True)
        self.channel_combo.clear()
        if pid == "python-can":
            for ch in ("PCAN_USBBUS1", "PCAN_USBBUS2", "PCAN_USBBUS3", "PCAN_USBBUS4"):
                self.channel_combo.addItem(ch)
            self.channel_combo.setCurrentIndex(0)
        else:
            self.channel_combo.setCurrentText("")
        self.channel_combo.blockSignals(False)
        if pid == "serial-kline":
            idx_10400 = self.bitrate_combo.findData(10_400)
            if idx_10400 >= 0:
                self.bitrate_combo.setCurrentIndex(idx_10400)
        elif pid in ("python-can", "j2534"):
            try:
                cur_br = self._parse_bitrate()
            except ValueError:
                cur_br = DEFAULT_BITRATE
            if cur_br < 50_000:
                idx_500k = self.bitrate_combo.findData(DEFAULT_BITRATE)
                if idx_500k >= 0:
                    self.bitrate_combo.setCurrentIndex(idx_500k)
        self.scan_status_label.hide()
        self._sync_connection_mode_ui()

    def scan_adapters(self) -> list[DiscoveredDevice]:
        """Discover adapters for the currently selected TransportProvider and populate channels."""
        pid = self._selected_provider_id()
        app = QApplication.instance()
        if app is not None:
            app.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            prov = self._transport_registry.get(pid)
            found = prov.discover()
        except Exception as exc:
            self._discovered_devices = []
            self.scan_status_label.setText(f"Discovery failed: {exc}")
            self.scan_status_label.show()
            return []
        finally:
            if app is not None:
                app.restoreOverrideCursor()

        self._discovered_devices = list(found)
        cur_idx = self.channel_combo.currentIndex()
        cur_text = self.channel_combo.currentText().strip()
        cur_data = (
            self.channel_combo.itemData(cur_idx)
            if cur_idx >= 0 and self.channel_combo.itemText(cur_idx) == self.channel_combo.currentText()
            else None
        )
        cur_channel = (
            cur_data.channel
            if isinstance(cur_data, DiscoveredDevice)
            else cur_text
        )
        stale_pcan_for_other = pid != "python-can" and cur_channel.upper().startswith("PCAN_USBBUS")
        self.channel_combo.blockSignals(True)
        self.channel_combo.clear()
        for dev in found:
            disp = _display_label_for_device(dev)
            self.channel_combo.addItem(disp, dev)
            idx = self.channel_combo.count() - 1
            tip = f"{dev.label}\n{dev.channel}" if dev.channel and dev.channel not in dev.label else dev.label
            self.channel_combo.setItemData(idx, tip, role=3)  # Qt.ItemDataRole.ToolTipRole
        matched_idx = next((i for i, d in enumerate(found) if d.channel == cur_channel), -1)
        if matched_idx >= 0:
            self.channel_combo.setCurrentIndex(matched_idx)
        elif found:
            if cur_text and not stale_pcan_for_other:
                self.channel_combo.addItem(cur_text, cur_data if isinstance(cur_data, DiscoveredDevice) else None)
            self.channel_combo.setCurrentIndex(0)
        elif cur_text and not stale_pcan_for_other:
            self.channel_combo.addItem(cur_text, cur_data if isinstance(cur_data, DiscoveredDevice) else None)
            self.channel_combo.setCurrentText(cur_text)
        self.channel_combo.blockSignals(False)
        if self.channel_combo.currentIndex() >= 0:
            self._on_discovered_channel_selected(self.channel_combo.currentIndex())
        if found:
            self.scan_status_label.setText(f"Discovered {len(found)} adapter(s) for {prov.provider_id}")
        else:
            self.scan_status_label.setText(f"No adapters discovered for {prov.provider_id}")
        self.scan_status_label.show()
        return list(found)

    def _on_discovered_channel_selected(self, idx: int) -> None:
        if idx < 0:
            return
        dev = self.channel_combo.itemData(idx)
        if isinstance(dev, DiscoveredDevice) and dev.interface:
            pid = self._selected_provider_id()
            if dev.provider_id != pid:
                return
            if pid == "j2534":
                cur_iface = self.interface_combo.currentText().strip().lower()
                if cur_iface:
                    self._sync_connection_mode_ui()
                    return
            try:
                prov = self._transport_registry.get(pid)
                supported = prov.supported_interfaces()
            except KeyError:
                supported = ()
            if not supported or dev.interface in supported or pid == "python-can":
                self.interface_combo.blockSignals(True)
                try:
                    self.interface_combo.setCurrentText(dev.interface)
                finally:
                    self.interface_combo.blockSignals(False)
                self._sync_connection_mode_ui()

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

    def _on_apply(self) -> None:
        try:
            bitrate = self._parse_bitrate()
        except ValueError as error:
            self.select_section(self._conn_tab_index)
            self.error_label.setText(str(error))
            self.error_label.show()
            self.bitrate_combo.setFocus()
            return
        provider_id = self._selected_provider_id()
        interface = self.interface_combo.currentText().strip().lower() or (
            "pcan"
            if provider_id == "python-can"
            else ("kline" if provider_id == "serial-kline" else "can")
        )
        if provider_id != "python-can":
            try:
                prov = self._transport_registry.get(provider_id)
                supported = prov.supported_interfaces()
            except KeyError:
                supported = ()
            if supported and interface not in supported:
                allowed = ", ".join(supported)
                self.select_section(self._conn_tab_index)
                self.error_label.setText(
                    f"Interface {interface!r} is not supported on {provider_id} (supported: {allowed})"
                )
                self.error_label.show()
                self.interface_combo.setFocus()
                return
        cur_ch_idx = self.channel_combo.currentIndex()
        cur_ch_data = (
            self.channel_combo.itemData(cur_ch_idx)
            if cur_ch_idx >= 0
            and self.channel_combo.itemText(cur_ch_idx) == self.channel_combo.currentText()
            else None
        )
        if isinstance(cur_ch_data, DiscoveredDevice):
            channel = cur_ch_data.channel.strip()
            channel_label = _display_label_for_device(cur_ch_data)
        else:
            channel = self.channel_combo.currentText().strip()
            channel_label = ""
        if not channel:
            if provider_id == "python-can":
                from nulz.transport.python_can import _INTERFACE_DEFAULT_CHANNELS

                channel = _INTERFACE_DEFAULT_CHANNELS.get(interface, "")
            if not channel and not self.demo_check.isChecked():
                self.select_section(self._conn_tab_index)
                self.error_label.setText(
                    f"Channel / DLL path is required for {provider_id}/{interface}"
                )
                self.error_label.show()
                self.channel_combo.setFocus()
                return
        for section, widget, tab_idx in self._plugin_sections_bound:
            validator = getattr(section, "validate", None)
            widget_validate = getattr(widget, "validate_settings", None)
            try:
                if callable(validator):
                    validator(widget)
                elif callable(widget_validate):
                    widget_validate()
            except Exception as error:
                self.select_section(tab_idx)
                self.error_label.setText(str(error))
                self.error_label.show()
                return
        for section, widget, tab_idx in self._plugin_sections_bound:
            on_apply = getattr(section, "on_apply", None)
            widget_apply = getattr(widget, "apply_settings", None)
            try:
                if callable(on_apply):
                    on_apply(widget)
                elif callable(widget_apply):
                    widget_apply()
            except Exception as error:
                self.select_section(tab_idx)
                self.error_label.setText(str(error))
                self.error_label.show()
                return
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
            channel_label=channel_label if (interface == "gs_usb" or provider_id == "j2534") else "",
        )
        self._committed = True
        self.accept()

    def reject(self) -> None:
        if not self._committed and self._last_previewed != (self._initial_theme, self._initial_scale):
            self._last_previewed = (self._initial_theme, self._initial_scale)
            if self._on_preview_appearance is not None:
                self._on_preview_appearance(self._initial_theme, self._initial_scale)
            elif self._on_preview_theme is not None:
                self._on_preview_theme(self._initial_theme)
        super().reject()
