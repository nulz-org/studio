"""Constants, result dataclass, sound overrides dialog, and page builders for SettingsDialog."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from nulz.audio import (
    CUE_LABELS,
    AudioCuePlayer,
    available_system_sounds,
    default_system_sound,
)
from nulz.model import DEFAULT_BITRATE
from nulz.qt_ui.theme import configure_form_layout
from nulz.settings import (
    DEFAULT_TOOLBAR_BUTTON_STYLE,
    DEFAULT_UI_RATE,
    DEFAULT_UPDATE_CHANNEL,
    default_logs_dir,
    normalize_sound_scheme,
    normalize_toolbar_button_style,
    normalize_update_channel,
)
from nulz.transport import DiscoveredDevice

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from nulz.qt_ui.dialogs.settings_dialog import SettingsDialog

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
    transport_options: dict[str, Any] = field(default_factory=dict)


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
    if pid == "sm2":
        raw = str(dev.label or "").strip()
        if raw.lower().startswith("sm2: "):
            raw = raw[5:].strip()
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
        root.addLayout(self._build_cue_form(overrides))
        root.addWidget(self._build_buttons())

    def _build_cue_form(self, overrides: dict[str, str]) -> QFormLayout:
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
            matched = next(
                (idx for idx in range(combo.count()) if str(combo.itemData(idx) or "") == cur),
                0,
            )
            combo.setCurrentIndex(matched)
            self._combos[cue_key] = combo

            play_btn = QPushButton("Play", self)
            play_btn.setFixedWidth(54)
            play_btn.clicked.connect(
                lambda _c=False, k=cue_key, cb=combo: self._preview_cue(
                    k, str(cb.currentData() or "")
                )
            )
            row.addWidget(combo, 1)
            row.addWidget(play_btn)
            form.addRow(cue_label, row)
        return form

    def _build_buttons(self) -> QDialogButtonBox:
        box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.RestoreDefaults
            | QDialogButtonBox.StandardButton.Cancel
            | QDialogButtonBox.StandardButton.Ok,
            self,
        )
        reset_btn = cast(
            "QPushButton | None", box.button(QDialogButtonBox.StandardButton.RestoreDefaults)
        )
        if reset_btn is not None:
            reset_btn.setText("Reset to Defaults")
            reset_btn.clicked.connect(self._reset_defaults)
        ok_btn = cast("QPushButton | None", box.button(QDialogButtonBox.StandardButton.Ok))
        if ok_btn is not None:
            ok_btn.setDefault(True)
        box.accepted.connect(self._on_ok)
        box.rejected.connect(self.reject)
        return box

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


def make_section_header(title: str, parent_w: QWidget) -> QLabel:
    lbl = QLabel(title, parent_w)
    lbl.setStyleSheet("font-size: 14px; font-weight: 600; padding-bottom: 2px;")
    return lbl


def _build_appearance_theme_and_scale(
    dlg: SettingsDialog,
    parent: QWidget,
    app_form: QFormLayout,
) -> None:
    theme_box = QWidget(parent)
    theme_col = QVBoxLayout(theme_box)
    theme_col.setContentsMargins(0, 0, 0, 0)
    theme_col.setSpacing(4)
    dlg.dark_radio = QRadioButton(
        "Dark Instrument - High-contrast console for cabin / night", theme_box
    )
    dlg.day_radio = QRadioButton("Daylight - Neutral light console for direct sunlight", theme_box)
    if dlg._initial_theme == "day":  # noqa: SLF001
        dlg.day_radio.setChecked(True)
    else:
        dlg.dark_radio.setChecked(True)
    dlg.dark_radio.toggled.connect(
        lambda checked: dlg._preview_appearance() if checked else None  # noqa: SLF001
    )
    dlg.day_radio.toggled.connect(
        lambda checked: dlg._preview_appearance() if checked else None  # noqa: SLF001
    )
    theme_col.addWidget(dlg.dark_radio)
    theme_col.addWidget(dlg.day_radio)
    app_form.addRow("Theme:", theme_box)

    dlg.ui_scale_combo = QComboBox(parent)
    norm_scale = dlg._initial_scale  # noqa: SLF001
    matched_idx = 0
    for idx, (lbl, val) in enumerate(UI_SCALE_OPTIONS):
        dlg.ui_scale_combo.addItem(lbl, val)
        if abs(val - norm_scale) < 0.01:
            matched_idx = idx
    if abs(float(dlg.ui_scale_combo.itemData(matched_idx)) - norm_scale) >= 0.01:
        dlg.ui_scale_combo.addItem(f"{round(norm_scale * 100)}%", norm_scale)
        matched_idx = dlg.ui_scale_combo.count() - 1
    dlg.ui_scale_combo.setCurrentIndex(matched_idx)
    dlg.ui_scale_combo.currentIndexChanged.connect(dlg._preview_appearance)  # noqa: SLF001
    app_form.addRow("UI Scale:", dlg.ui_scale_combo)


def _build_appearance_checkboxes(
    dlg: SettingsDialog,
    parent: QWidget,
    *,
    show_fps_overlay: bool,
    dock_hover_open: bool,
    sound_effects: bool,
) -> QWidget:
    opts_box = QWidget(parent)
    opts_col = QVBoxLayout(opts_box)
    opts_col.setContentsMargins(0, 2, 0, 0)
    opts_col.setSpacing(6)
    dlg.fps_check = QCheckBox("Show FPS && frame-time overlay", opts_box)
    dlg.fps_check.setChecked(bool(show_fps_overlay))
    opts_col.addWidget(dlg.fps_check)

    dlg.dock_hover_check = QCheckBox("Auto-Hide side panels open on mouse hover", opts_box)
    dlg.dock_hover_check.setChecked(bool(dock_hover_open))
    opts_col.addWidget(dlg.dock_hover_check)

    dlg.sound_check = QCheckBox(
        "Enable sound effects (connect, stream, record, marker, AI)", opts_box
    )
    dlg.sound_check.setChecked(bool(sound_effects))
    dlg.sound_check.toggled.connect(dlg._sync_sound_controls)  # noqa: SLF001
    opts_col.addWidget(dlg.sound_check)
    return opts_box


def build_appearance_page(  # noqa: PLR0913
    dlg: SettingsDialog,
    *,
    toolbar_button_style: str,
    unit_system: str,
    sound_scheme: str,
    show_fps_overlay: bool,
    dock_hover_open: bool,
    sound_effects: bool,
) -> QWidget:
    appearance_tab = QWidget(dlg.pages_stack)
    app_layout = QVBoxLayout(appearance_tab)
    app_layout.setContentsMargins(6, 4, 6, 4)
    app_layout.setSpacing(10)
    app_layout.addWidget(make_section_header("Appearance & Audio", appearance_tab))

    app_form = configure_form_layout(QFormLayout(), spacing=9)
    _build_appearance_theme_and_scale(dlg, appearance_tab, app_form)

    dlg.toolbar_style_combo = QComboBox(appearance_tab)
    norm_tb = normalize_toolbar_button_style(toolbar_button_style)
    tb_idx = 0
    for idx, (lbl, val) in enumerate(TOOLBAR_STYLE_OPTIONS):
        dlg.toolbar_style_combo.addItem(lbl, val)
        if val == norm_tb:
            tb_idx = idx
    dlg.toolbar_style_combo.setCurrentIndex(tb_idx)
    app_form.addRow("Toolbar Style:", dlg.toolbar_style_combo)

    dlg.unit_system_combo = QComboBox(appearance_tab)
    norm_units = "imperial" if str(unit_system or "").strip().lower() == "imperial" else "metric"
    unit_idx = 0
    for idx, (lbl, val) in enumerate(UNIT_SYSTEM_OPTIONS):
        dlg.unit_system_combo.addItem(lbl, val)
        if val == norm_units:
            unit_idx = idx
    dlg.unit_system_combo.setCurrentIndex(unit_idx)
    app_form.addRow("Display Units:", dlg.unit_system_combo)

    sound_row = QHBoxLayout()
    sound_row.setSpacing(8)
    dlg.sound_scheme_combo = QComboBox(appearance_tab)
    norm_scheme = normalize_sound_scheme(sound_scheme)
    scheme_idx = 0
    for idx, (lbl, val) in enumerate(SOUND_SCHEME_OPTIONS):
        dlg.sound_scheme_combo.addItem(lbl, val)
        if val == norm_scheme:
            scheme_idx = idx
    dlg.sound_scheme_combo.setCurrentIndex(scheme_idx)
    dlg.configure_sounds_btn = QPushButton("Configure Sounds...", appearance_tab)
    dlg.configure_sounds_btn.clicked.connect(dlg._open_sound_overrides)  # noqa: SLF001
    sound_row.addWidget(dlg.sound_scheme_combo)
    sound_row.addWidget(dlg.configure_sounds_btn)
    sound_row.addStretch(1)
    app_form.addRow("Sound Pack:", sound_row)

    app_form.addRow(
        "Interface:",
        _build_appearance_checkboxes(
            dlg,
            appearance_tab,
            show_fps_overlay=show_fps_overlay,
            dock_hover_open=dock_hover_open,
            sound_effects=sound_effects,
        ),
    )

    app_layout.addLayout(app_form)
    dlg._sync_sound_controls()  # noqa: SLF001
    app_layout.addStretch(1)
    return appearance_tab


def _build_provider_and_channel_rows(  # noqa: PLR0913
    dlg: SettingsDialog,
    conn_tab: QWidget,
    form: QFormLayout,
    *,
    provider_id: str,
    interface: str,
    channel: str,
    channel_label: str,
) -> None:
    dlg.provider_combo = QComboBox(conn_tab)
    dlg.provider_combo.setSizeAdjustPolicy(
        QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
    )
    dlg.provider_combo.setMinimumContentsLength(24)
    init_prov = (provider_id or "python-can").strip().lower()
    matched_prov_idx = 0
    for prov in dlg._transport_registry.providers():  # noqa: SLF001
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
        dlg.provider_combo.addItem(lbl, prov.provider_id)
        if prov.provider_id == init_prov:
            matched_prov_idx = dlg.provider_combo.count() - 1
    dlg.provider_combo.setCurrentIndex(matched_prov_idx)
    dlg.provider_combo.currentIndexChanged.connect(dlg._on_provider_changed)  # noqa: SLF001
    form.addRow("Adapter provider:", dlg.provider_combo)

    dlg.interface_combo = QComboBox(conn_tab)
    dlg.interface_combo.setEditable(True)
    form.addRow("Backend / protocol:", dlg.interface_combo)

    ch_row = QHBoxLayout()
    ch_row.setContentsMargins(0, 0, 0, 0)
    ch_row.setSpacing(6)
    dlg.channel_combo = QComboBox(conn_tab)
    dlg.channel_combo.setEditable(True)
    init_iface = (interface or "").strip().lower()
    friendly_ch = (
        channel_label.strip() if (init_iface == "gs_usb" or init_prov in {"j2534", "sm2"}) else ""
    )
    if channel and friendly_ch and friendly_ch != channel:
        lbl_prefix = (
            "J2534" if init_prov == "j2534" else ("sm2" if init_prov == "sm2" else "gs_usb")
        )
        init_dev = DiscoveredDevice(
            provider_id=init_prov,
            interface=init_iface or "can",
            channel=channel,
            label=f"{lbl_prefix}: {friendly_ch}",
            protocol_hint=init_iface or "can",
        )
        dlg.channel_combo.addItem(friendly_ch, init_dev)
        idx_init = dlg.channel_combo.count() - 1
        dlg.channel_combo.setItemData(idx_init, channel, role=3)
        dlg.channel_combo.setCurrentIndex(idx_init)
    else:
        if channel and dlg.channel_combo.findText(channel) < 0:
            dlg.channel_combo.addItem(channel)
        dlg.channel_combo.setCurrentText(channel)
    dlg.channel_combo.currentIndexChanged.connect(
        dlg._on_discovered_channel_selected  # noqa: SLF001
    )
    dlg.scan_adapters_btn = QPushButton("Scan...", conn_tab)
    dlg.scan_adapters_btn.setToolTip(
        "Discover connected adapters, J2534 PassThru DLLs (32/64-bit), and serial ports"
    )
    dlg.scan_adapters_btn.clicked.connect(dlg.scan_adapters)
    dlg.browse_dll_btn = QPushButton("Browse...", conn_tab)
    dlg.browse_dll_btn.setToolTip("Select a J2534 PassThru DLL file manually")
    dlg.browse_dll_btn.clicked.connect(dlg._browse_j2534_dll)  # noqa: SLF001
    ch_row.addWidget(dlg.channel_combo, 1)
    ch_row.addWidget(dlg.scan_adapters_btn)
    ch_row.addWidget(dlg.browse_dll_btn)
    form.addRow("Adapter / channel:", ch_row)


def build_connection_page(  # noqa: PLR0913
    dlg: SettingsDialog,
    *,
    provider_id: str,
    interface: str,
    channel: str,
    channel_label: str,
    bitrate: int,
    ack: bool,
    demo: bool,
    auto_connect: bool,
) -> QWidget:
    conn_tab = QWidget(dlg.pages_stack)
    conn_outer = QVBoxLayout(conn_tab)
    conn_outer.setContentsMargins(6, 4, 6, 4)
    conn_outer.setSpacing(10)
    conn_outer.addWidget(make_section_header("Connection & Adapter", conn_tab))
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
    _build_provider_and_channel_rows(
        dlg,
        conn_tab,
        form,
        provider_id=provider_id,
        interface=interface,
        channel=channel,
        channel_label=channel_label,
    )

    dlg.scan_status_label = QLabel("", conn_tab)
    dlg.scan_status_label.setProperty("role", "muted")
    dlg.scan_status_label.hide()
    form.addRow("", dlg.scan_status_label)

    dlg.bitrate_combo = QComboBox(conn_tab)
    dlg.bitrate_combo.setEditable(True)
    init_bitrate = int(bitrate or DEFAULT_BITRATE)
    matched_br = -1
    for idx, (blbl, bval) in enumerate(BITRATE_OPTIONS):
        dlg.bitrate_combo.addItem(blbl, bval)
        if bval == init_bitrate:
            matched_br = idx
    if matched_br >= 0:
        dlg.bitrate_combo.setCurrentIndex(matched_br)
    else:
        dlg.bitrate_combo.setCurrentText(str(init_bitrate))
    form.addRow("Bitrate / baud:", dlg.bitrate_combo)

    dlg.conn_capability_label = QLabel("", conn_tab)
    dlg.conn_capability_label.setProperty("role", "muted")
    dlg.conn_capability_label.setWordWrap(True)
    dlg.conn_capability_label.hide()
    form.addRow("", dlg.conn_capability_label)

    dlg._conn_form = form  # noqa: SLF001
    dlg._conn_tab = conn_tab  # noqa: SLF001
    dlg._provider_option_widgets = {}  # noqa: SLF001
    dlg._provider_option_rows = []  # noqa: SLF001

    dlg._populate_interfaces_for_provider(preferred_interface=interface)  # noqa: SLF001
    dlg.interface_combo.currentTextChanged.connect(dlg._on_interface_changed)  # noqa: SLF001

    dlg.ack_check = QCheckBox(
        "ACK \u00b7 active acknowledgement (required for control frames)", conn_tab
    )
    dlg.ack_check.setChecked(bool(ack))
    form.addRow("", dlg.ack_check)

    dlg.demo_check = QCheckBox("DEMO \u00b7 deterministic software source", conn_tab)
    dlg.demo_check.setChecked(bool(demo))
    form.addRow("", dlg.demo_check)

    dlg.auto_connect_check = QCheckBox("Auto-connect to adapter on startup", conn_tab)
    dlg.auto_connect_check.setChecked(bool(auto_connect))
    form.addRow("", dlg.auto_connect_check)
    conn_outer.addLayout(form)
    conn_outer.addStretch(1)
    return conn_tab


def build_recording_page(
    dlg: SettingsDialog,
    *,
    logs_dir: str,
    record_trc: bool,
) -> QWidget:
    rec_tab = QWidget(dlg.pages_stack)
    rec_outer = QVBoxLayout(rec_tab)
    rec_outer.setContentsMargins(6, 4, 6, 4)
    rec_outer.setSpacing(10)
    rec_outer.addWidget(make_section_header("Recording & Logs", rec_tab))
    rec_form = configure_form_layout(QFormLayout(), spacing=9)
    dir_row = QHBoxLayout()
    dir_row.setContentsMargins(0, 0, 0, 0)
    dir_row.setSpacing(6)
    dlg.logs_dir_edit = QLineEdit(logs_dir, rec_tab)
    dlg.logs_dir_edit.setPlaceholderText(str(default_logs_dir()))
    dlg.logs_dir_edit.setCursorPosition(0)
    dir_row.addWidget(dlg.logs_dir_edit, 1)
    dlg.browse_logs_btn = QPushButton("Browse...", rec_tab)
    dlg.browse_logs_btn.clicked.connect(dlg._browse_logs_dir)  # noqa: SLF001
    dir_row.addWidget(dlg.browse_logs_btn)
    rec_form.addRow("Logs folder:", dir_row)

    dlg.trc_check = QCheckBox("TRC \u00b7 pair raw PCAN CAN trace on record", rec_tab)
    dlg.trc_check.setChecked(bool(record_trc))
    rec_form.addRow("", dlg.trc_check)
    rec_outer.addLayout(rec_form)
    rec_outer.addStretch(1)
    return rec_tab


def build_updates_page(
    dlg: SettingsDialog,
    *,
    update_channel: str,
    auto_check_updates: bool,
    on_check_updates: Callable[[], None] | None,
) -> QWidget:
    upd_tab = QWidget(dlg.pages_stack)
    upd_layout = QVBoxLayout(upd_tab)
    upd_layout.setContentsMargins(6, 4, 6, 4)
    upd_layout.setSpacing(10)
    upd_layout.addWidget(make_section_header("Software Updates", upd_tab))

    upd_form = configure_form_layout(QFormLayout(), spacing=9)
    upd_row = QHBoxLayout()
    upd_row.setContentsMargins(0, 0, 0, 0)
    upd_row.setSpacing(8)
    dlg.update_channel_combo = QComboBox(upd_tab)
    norm_channel = normalize_update_channel(update_channel)
    ch_idx = 0
    for idx, (lbl, val) in enumerate(UPDATE_CHANNEL_OPTIONS):
        dlg.update_channel_combo.addItem(lbl, val)
        if val == norm_channel:
            ch_idx = idx
    dlg.update_channel_combo.setCurrentIndex(ch_idx)
    upd_row.addWidget(dlg.update_channel_combo)
    if on_check_updates is not None:
        dlg.check_updates_now_btn = QPushButton("Check Now...", upd_tab)
        dlg.check_updates_now_btn.clicked.connect(on_check_updates)
        upd_row.addWidget(dlg.check_updates_now_btn)
    upd_row.addStretch(1)
    upd_form.addRow("Update channel:", upd_row)

    dlg.auto_update_check = QCheckBox("Check for updates automatically", upd_tab)
    dlg.auto_update_check.setChecked(bool(auto_check_updates))
    upd_form.addRow("", dlg.auto_update_check)

    dlg._skipped_row = QWidget(upd_tab)  # noqa: SLF001
    skipped_layout = QHBoxLayout(dlg._skipped_row)  # noqa: SLF001
    skipped_layout.setContentsMargins(0, 0, 0, 0)
    skipped_layout.setSpacing(8)
    dlg.skipped_version_label = QLabel("", dlg._skipped_row)  # noqa: SLF001
    dlg.skipped_version_label.setProperty("role", "muted")
    dlg.clear_skipped_btn = QPushButton("Reset Skipped", dlg._skipped_row)  # noqa: SLF001
    dlg.clear_skipped_btn.clicked.connect(dlg._clear_skipped_version)  # noqa: SLF001
    skipped_layout.addWidget(dlg.skipped_version_label, 1)
    skipped_layout.addWidget(dlg.clear_skipped_btn)
    upd_form.addRow("", dlg._skipped_row)  # noqa: SLF001
    dlg._sync_skipped_version_ui()  # noqa: SLF001
    upd_layout.addLayout(upd_form)
    upd_layout.addStretch(1)
    return upd_tab


_CORE_CONN_OPTION_KEYS: frozenset[str] = frozenset({"interface", "channel", "bitrate"})


def _sync_sm2_termination_state(dlg: SettingsDialog) -> None:
    pins_w = dlg._provider_option_widgets.get("can_pins")  # noqa: SLF001
    term_w = dlg._provider_option_widgets.get("termination_120_ohm")  # noqa: SLF001
    if not isinstance(pins_w, QComboBox) or not isinstance(term_w, QCheckBox):
        return
    is_6_14 = str(pins_w.currentData() or pins_w.currentText()).strip() == "6/14"
    if not is_6_14:
        term_w.setChecked(False)
    term_w.setEnabled(is_6_14)


def _insert_provider_option_row(
    dlg: SettingsDialog,
    form: QFormLayout,
    row_idx: int,
    spec: Any,  # noqa: ANN401
    val: Any,  # noqa: ANN401
) -> None:
    parent = dlg._conn_tab  # noqa: SLF001
    if spec.option_type == "choice":
        cb = QComboBox(parent)
        matched = 0
        for idx, (clbl, cval) in enumerate(spec.choices):
            cb.addItem(clbl, cval)
            if cval == val or str(cval) == str(val):
                matched = idx
        cb.setCurrentIndex(matched)
        widget: QWidget = cb
        row_label = f"{spec.label}:"
    elif spec.option_type == "bool":
        chk = QCheckBox(spec.label, parent)
        chk.setChecked(bool(val))
        widget = chk
        row_label = ""
    else:
        le = QLineEdit(str(val if val is not None else ""), parent)
        if spec.placeholder:
            le.setPlaceholderText(spec.placeholder)
        widget = le
        row_label = f"{spec.label}:"
    if spec.description:
        widget.setToolTip(spec.description)
    dlg._provider_option_widgets[spec.key] = widget  # noqa: SLF001
    dlg._provider_option_rows.append(widget)  # noqa: SLF001
    form.insertRow(row_idx, row_label, widget)


def sync_provider_options_ui(
    dlg: SettingsDialog,
    *,
    initial_options: Mapping[str, Any] | None = None,
) -> None:
    """Populate session-only provider-specific option rows inline in the Connection form."""
    form = dlg._conn_form  # noqa: SLF001
    for prev_w in dlg._provider_option_rows:  # noqa: SLF001
        form.removeRow(prev_w)
    dlg._provider_option_rows.clear()  # noqa: SLF001
    dlg._provider_option_widgets.clear()  # noqa: SLF001

    pid = dlg._selected_provider_id()  # noqa: SLF001
    try:
        prov = dlg._transport_registry.get(pid)  # noqa: SLF001
        specs = tuple(s for s in prov.option_specs() if s.key not in _CORE_CONN_OPTION_KEYS)
    except KeyError:
        specs = ()

    if not specs or pid == "serial-kline":
        return

    pos = form.getWidgetPosition(dlg.conn_capability_label)
    anchor_row = int(pos[0]) if isinstance(pos, tuple) and pos else -1
    insert_at = anchor_row + 1 if anchor_row >= 0 else form.rowCount()
    opts = dict(initial_options or {})
    for offset, spec in enumerate(specs):
        _insert_provider_option_row(
            dlg, form, insert_at + offset, spec, opts.get(spec.key, spec.default)
        )

    if pid == "sm2":
        pins_w = dlg._provider_option_widgets.get("can_pins")  # noqa: SLF001
        if isinstance(pins_w, QComboBox):
            pins_w.currentIndexChanged.connect(lambda _idx=0: _sync_sm2_termination_state(dlg))
        _sync_sm2_termination_state(dlg)


def collect_provider_options(dlg: SettingsDialog) -> dict[str, Any]:
    """Read current session-only provider-specific option values (never persisted)."""
    out: dict[str, Any] = {}
    for key, widget in dlg._provider_option_widgets.items():  # noqa: SLF001
        if isinstance(widget, QComboBox):
            data = widget.currentData()
            out[key] = data if data is not None else widget.currentText().strip()
        elif isinstance(widget, QCheckBox):
            out[key] = bool(widget.isChecked())
        elif isinstance(widget, QLineEdit):
            text = widget.text().strip()
            if text:
                out[key] = text
    return out
