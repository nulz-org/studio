"""Settings dialog: persisted Appearance / UI Refresh Rate + memory-only Connection & Protocol."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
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
from tools.can_dashboard.settings import UI_RATES, normalize_theme


@dataclass(frozen=True)
class SettingsDialogResult:
    theme: str
    ui_rate: int
    channel: str
    can_id: int
    ack: bool
    demo: bool
    autostart: bool
    record_trc: bool


class SettingsDialog(QDialog):
    """Unified Settings dialog separating persisted display prefs from in-memory CAN flags."""

    def __init__(
        self,
        *,
        theme: str,
        ui_rate: int,
        channel: str,
        can_id: int,
        ack: bool,
        demo: bool,
        autostart: bool,
        record_trc: bool,
        on_preview_theme: Callable[[str], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.setMinimumWidth(420)
        self._initial_theme = normalize_theme(theme)
        self._on_preview_theme = on_preview_theme
        self._committed = False
        self.result_value: SettingsDialogResult | None = None

        root = QVBoxLayout(self)
        root.setSpacing(10)

        # Appearance
        appearance_box = QGroupBox("Appearance", self)
        app_layout = QVBoxLayout(appearance_box)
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

        rate_row = QHBoxLayout()
        rate_row.addWidget(QLabel("UI Refresh Rate"))
        self.ui_rate_combo = QComboBox()
        rate_labels = {
            10: "10 Hz · Low CPU",
            20: "20 Hz · Balanced",
            30: "30 Hz · Smooth (Default)",
            60: "60 Hz · Native 60 FPS",
        }
        for rate in UI_RATES:
            self.ui_rate_combo.addItem(rate_labels.get(rate, f"{rate} Hz"), rate)
        rate_idx = self.ui_rate_combo.findData(ui_rate)
        if rate_idx >= 0:
            self.ui_rate_combo.setCurrentIndex(rate_idx)
        rate_row.addWidget(self.ui_rate_combo, 1)
        app_layout.addLayout(rate_row)
        root.addWidget(appearance_box)

        # Connection & Protocol (memory-only for CAN params)
        conn_box = QGroupBox("Connection & Protocol (CAN parameters are session-only)", self)
        form = QFormLayout(conn_box)
        self.channel_combo = QComboBox()
        self.channel_combo.setEditable(True)
        for ch in ("PCAN_USBBUS1", "PCAN_USBBUS2", "PCAN_USBBUS3", "PCAN_USBBUS4"):
            self.channel_combo.addItem(ch)
        self.channel_combo.setCurrentText(channel)
        form.addRow("CAN interface", self.channel_combo)

        self.can_id_edit = QLineEdit(f"0x{can_id:03X}")
        self.can_id_edit.setPlaceholderText("0x6F0")
        form.addRow("CAN Frame ID", self.can_id_edit)

        self.ack_check = QCheckBox("ACK · active acknowledgement (required for control frames)")
        self.ack_check.setChecked(bool(ack))
        form.addRow("", self.ack_check)

        self.demo_check = QCheckBox("DEMO · deterministic software source")
        self.demo_check.setChecked(bool(demo))
        form.addRow("", self.demo_check)

        self.auto_check = QCheckBox("AUTO · ECU EEPROM telemetry autostart")
        self.auto_check.setChecked(bool(autostart))
        form.addRow("", self.auto_check)

        self.trc_check = QCheckBox("TRC · pair raw PCAN CAN trace on record")
        self.trc_check.setChecked(bool(record_trc))
        form.addRow("", self.trc_check)
        root.addWidget(conn_box)

        self.error_label = QLabel("")
        self.error_label.setStyleSheet("color: #ff5752;")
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
            self.can_id_edit.setFocus()
            return
        channel = self.channel_combo.currentText().strip() or "PCAN_USBBUS1"
        ui_rate = int(self.ui_rate_combo.currentData())
        self.result_value = SettingsDialogResult(
            theme=self._selected_theme(),
            ui_rate=ui_rate,
            channel=channel,
            can_id=can_id,
            ack=self.ack_check.isChecked(),
            demo=self.demo_check.isChecked(),
            autostart=self.auto_check.isChecked(),
            record_trc=self.trc_check.isChecked(),
        )
        self._committed = True
        self.accept()

    def reject(self) -> None:
        if not self._committed and self._on_preview_theme is not None:
            self._on_preview_theme(self._initial_theme)
        super().reject()
