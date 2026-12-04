"""Settings dialog: Appearance, Recording & Logs, and memory-only Connection & Protocol."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.cli import parse_standard_can_id
from tools.can_dashboard.settings import (
    DEFAULT_UI_RATE,
    default_logs_dir,
    normalize_theme,
    normalize_ui_scale,
)

UI_SCALE_OPTIONS: tuple[tuple[str, float], ...] = (
    ("100% (Default)", 1.0),
    ("110%", 1.1),
    ("115%", 1.15),
    ("125%", 1.25),
    ("140%", 1.4),
    ("150%", 1.5),
)


@dataclass(frozen=True)
class SettingsDialogResult:
    theme: str
    logs_dir: str
    show_fps_overlay: bool
    channel: str
    can_id: int
    ack: bool
    demo: bool
    autostart: bool
    record_trc: bool
    ui_rate: int = DEFAULT_UI_RATE
    ui_scale: float = 1.0
    sound_effects: bool = True


class SettingsDialog(QDialog):
    """Unified Settings dialog grouped into Appearance, Recording & Logs, and Connection & Protocol."""

    def __init__(
        self,
        *,
        theme: str,
        logs_dir: str = "",
        show_fps_overlay: bool = False,
        channel: str,
        can_id: int,
        ack: bool,
        demo: bool,
        autostart: bool,
        record_trc: bool,
        ui_rate: int = DEFAULT_UI_RATE,
        ui_scale: float = 1.0,
        sound_effects: bool = True,
        on_preview_theme: Callable[[str], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.setMinimumWidth(460)
        self._initial_theme = normalize_theme(theme)
        self._on_preview_theme = on_preview_theme
        self._committed = False
        self.result_value: SettingsDialogResult | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        # Appearance
        appearance_box = QGroupBox("Appearance", self)
        app_layout = QVBoxLayout(appearance_box)
        app_layout.setSpacing(6)
        self.dark_radio = QRadioButton("Dark Instrument - High-contrast black console for cabin / night")
        self.day_radio = QRadioButton("Daylight - Pure neutral white console for direct sunlight")
        if self._initial_theme == "day":
            self.day_radio.setChecked(True)
        else:
            self.dark_radio.setChecked(True)
        self.dark_radio.toggled.connect(self._preview_theme)
        self.day_radio.toggled.connect(self._preview_theme)
        app_layout.addWidget(self.dark_radio)
        app_layout.addWidget(self.day_radio)

        self.fps_check = QCheckBox("Show FPS && frame-time overlay")
        self.fps_check.setChecked(bool(show_fps_overlay))
        app_layout.addWidget(self.fps_check)

        self.sound_check = QCheckBox("Play audio cues (connect, disconnect, stream, record, marker)")
        self.sound_check.setChecked(bool(sound_effects))
        app_layout.addWidget(self.sound_check)

        scale_row = QHBoxLayout()
        scale_row.setSpacing(8)
        scale_lbl = QLabel("UI Scale:", appearance_box)
        self.ui_scale_combo = QComboBox(appearance_box)
        norm_scale = normalize_ui_scale(ui_scale)
        matched_idx = 0
        for idx, (lbl, val) in enumerate(UI_SCALE_OPTIONS):
            self.ui_scale_combo.addItem(lbl, val)
            if abs(val - norm_scale) < 0.01:
                matched_idx = idx
        if abs(float(self.ui_scale_combo.itemData(matched_idx)) - norm_scale) >= 0.01:
            self.ui_scale_combo.addItem(f"{int(round(norm_scale * 100))}%", norm_scale)
            matched_idx = self.ui_scale_combo.count() - 1
        self.ui_scale_combo.setCurrentIndex(matched_idx)
        scale_hint = QLabel("(applies on restart)", appearance_box)
        scale_hint.setProperty("role", "muted")
        scale_row.addWidget(scale_lbl)
        scale_row.addWidget(self.ui_scale_combo)
        scale_row.addWidget(scale_hint)
        scale_row.addStretch(1)
        app_layout.addLayout(scale_row)
        root.addWidget(appearance_box)

        # Recording & Logs (persisted)
        rec_box = QGroupBox("Recording && Logs", self)
        rec_form = QFormLayout(rec_box)
        rec_form.setSpacing(8)
        dir_row = QHBoxLayout()
        dir_row.setSpacing(6)
        self.logs_dir_edit = QLineEdit(logs_dir)
        self.logs_dir_edit.setPlaceholderText(str(default_logs_dir()))
        dir_row.addWidget(self.logs_dir_edit, 1)
        self.browse_logs_btn = QPushButton("Browse...", rec_box)
        self.browse_logs_btn.clicked.connect(self._browse_logs_dir)
        dir_row.addWidget(self.browse_logs_btn)
        rec_form.addRow("Logs folder", dir_row)

        self.trc_check = QCheckBox("TRC \u00b7 pair raw PCAN CAN trace on record")
        self.trc_check.setChecked(bool(record_trc))
        rec_form.addRow("", self.trc_check)
        root.addWidget(rec_box)

        # Connection & Protocol (memory-only for CAN params)
        conn_box = QGroupBox("Connection && Protocol (CAN parameters are session-only)", self)
        form = QFormLayout(conn_box)
        form.setSpacing(8)
        self.channel_combo = QComboBox()
        self.channel_combo.setEditable(True)
        for ch in ("PCAN_USBBUS1", "PCAN_USBBUS2", "PCAN_USBBUS3", "PCAN_USBBUS4"):
            self.channel_combo.addItem(ch)
        self.channel_combo.setCurrentText(channel)
        form.addRow("CAN interface", self.channel_combo)

        self.can_id_edit = QLineEdit(f"0x{can_id:03X}")
        self.can_id_edit.setPlaceholderText("0x6F0")
        form.addRow("CAN Frame ID", self.can_id_edit)

        self.ack_check = QCheckBox("ACK \u00b7 active acknowledgement (required for control frames)")
        self.ack_check.setChecked(bool(ack))
        form.addRow("", self.ack_check)

        self.demo_check = QCheckBox("DEMO \u00b7 deterministic software source")
        self.demo_check.setChecked(bool(demo))
        form.addRow("", self.demo_check)

        self.auto_check = QCheckBox("AUTO \u00b7 ECU EEPROM telemetry autostart")
        self.auto_check.setChecked(bool(autostart))
        form.addRow("", self.auto_check)
        root.addWidget(conn_box)

        self.error_label = QLabel("")
        self.error_label.setProperty("role", "error")
        self.error_label.hide()
        root.addWidget(self.error_label)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(self.reject)
        self.apply_btn = QPushButton("Apply")
        self.apply_btn.setProperty("accent", "true")
        self.apply_btn.setDefault(True)
        self.apply_btn.clicked.connect(self._on_apply)
        buttons.addWidget(self.cancel_btn)
        buttons.addWidget(self.apply_btn)
        root.addLayout(buttons)

    def _browse_logs_dir(self) -> None:
        start = self.logs_dir_edit.text().strip() or str(default_logs_dir())
        chosen = QFileDialog.getExistingDirectory(self, "Select Recordings Folder", start)
        if chosen:
            self.logs_dir_edit.setText(chosen)

    def _selected_theme(self) -> str:
        return "day" if self.day_radio.isChecked() else "dark"

    def _preview_theme(self) -> None:
        if self._on_preview_theme is not None:
            self._on_preview_theme(self._selected_theme())

    def _on_apply(self) -> None:
        raw_id = self.can_id_edit.text().strip()
        try:
            can_id = parse_standard_can_id(raw_id)
        except ValueError as error:
            self.error_label.setText(str(error))
            self.error_label.show()
            self.can_id_edit.setFocus()
            return
        self.error_label.hide()
        channel = self.channel_combo.currentText().strip() or "PCAN_USBBUS1"
        self.result_value = SettingsDialogResult(
            theme=self._selected_theme(),
            logs_dir=self.logs_dir_edit.text().strip(),
            show_fps_overlay=self.fps_check.isChecked(),
            channel=channel,
            can_id=can_id,
            ack=self.ack_check.isChecked(),
            demo=self.demo_check.isChecked(),
            autostart=self.auto_check.isChecked(),
            record_trc=self.trc_check.isChecked(),
            ui_rate=DEFAULT_UI_RATE,
            ui_scale=normalize_ui_scale(self.ui_scale_combo.currentData()),
            sound_effects=self.sound_check.isChecked(),
        )
        self._committed = True
        self.accept()

    def reject(self) -> None:
        if not self._committed and self._on_preview_theme is not None:
            self._on_preview_theme(self._initial_theme)
        super().reject()
