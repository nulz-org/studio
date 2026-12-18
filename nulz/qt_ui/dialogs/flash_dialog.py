"""Fail-closed ECU Flasher dialog integrating ``FlashStateMachine`` and ``FlashProvider`` plugins."""

from __future__ import annotations

import hashlib
from pathlib import Path
import threading
import time
from typing import Any, Callable

from PySide6.QtCore import QLocale, QObject, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.qt_ui.theme import MONO_CSS, configure_form_layout

from tools.can_dashboard.flashing import (
    FlashCompareReport,
    FlashEcuIdentity,
    FlashOperation,
    FlashPolicy,
    FlashPreflightReport,
    FlashProgress,
    FlashSessionOutcome,
    FlashState,
    FlashStateMachine,
    FlashWriteMode,
    expected_confirmation_token,
    is_point_of_no_return_state,
    provider_capabilities,
)
from tools.can_dashboard.flashing.engine import _ids_compatible
from tools.can_dashboard.plugins.api import FlashProvider, FlashRegistry, TransportRegistry
from tools.can_dashboard.rom.checksums import (
    ChecksumRegistry,
    ChecksumReport,
    verify_rom_definition_checksums,
)
from tools.can_dashboard.rom.defs import RomDefinition
from tools.can_dashboard.rom.engine import MAX_ROM_IMAGE_BYTES, safe_read_file_bytes
from tools.can_dashboard.transport.base import TransportConfig

_UNSET: Any = object()


class _FlashWorkerSignals(QObject):
    """Unparented signal bridge carrying background worker updates safely to the Qt GUI thread."""

    state_changed = Signal(str, bool)
    progress = Signal(object)
    preflight_finished = Signal(int, object)
    op_finished = Signal(int, object)
    identify_finished = Signal(int, object, str)
    eeprom_finished = Signal(int, object, str, str)
    worker_exited = Signal()


class FlashDialog(QDialog):
    """Unified fail-closed Read / Verify / Compare / Write / Recovery workflow dialog."""

    def __init__(
        self,
        flash_registry: FlashRegistry,
        *,
        checksum_registry: ChecksumRegistry | None = None,
        transport_registry: TransportRegistry | None = None,
        connection_factory: Callable[[FlashProvider], Any] | None = None,
        default_transport_provider: str = "",
        default_channel: str = "",
        default_interface: str = "",
        default_bitrate: int = 500_000,
        default_reset_channel: bool = False,
        active_rom_bytes: bytes | None = None,
        active_rom_definition: RomDefinition | None = None,
        active_rom_label: str = "",
        active_rom_dirty: bool = False,
        active_rom_mirror_mismatches: int = 0,
        rom_definition_resolver: Callable[[bytes], RomDefinition | None] | None = None,
        live_bus_conflict_provider: Callable[[], str] | None = None,
        on_disconnect_live_bus: Callable[[], None] | None = None,
        backup_dir: Path | str | None = None,
        on_flashing_active_changed: Callable[[bool], None] | None = None,
        on_rom_read: Callable[[bytes, Path | None], None] | None = None,
        get_dir: Callable[[str], str] | None = None,
        remember_dir: Callable[[str, str | Path], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._registry = flash_registry
        self._transport_registry = transport_registry
        self._connection_factory = connection_factory
        self._default_transport_provider = default_transport_provider.strip()
        self._default_channel = default_channel.strip()
        self._default_interface = default_interface.strip()
        self._default_bitrate = int(default_bitrate) if default_bitrate else 500_000
        self._default_reset_channel = bool(default_reset_channel)
        self._rom_definition_resolver = rom_definition_resolver
        self._live_bus_conflict_provider = live_bus_conflict_provider
        self._on_disconnect_live_bus = on_disconnect_live_bus
        self._on_flashing_active_changed = on_flashing_active_changed
        self._on_rom_read = on_rom_read
        self._get_dir = get_dir
        self._remember_dir = remember_dir

        self._target_image: bytes = bytes(active_rom_bytes) if active_rom_bytes else b""
        self._rom_definition: RomDefinition | None = active_rom_definition
        self._target_label: str = active_rom_label
        self._target_dirty: bool = bool(active_rom_dirty)
        self._target_mirror_mismatches: int = int(active_rom_mirror_mismatches)
        if self._target_image and self._rom_definition is None and self._rom_definition_resolver is not None:
            try:
                self._rom_definition = self._rom_definition_resolver(self._target_image)
            except Exception:
                self._rom_definition = None

        self._last_backup_path: Path | None = None
        self._last_backup_bytes: bytes | None = None
        self._last_backup_definition: RomDefinition | None = None
        self._last_read_bytes: bytes | None = None
        self._last_read_path: Path | None = None
        self._last_identity: FlashEcuIdentity | None = None
        self._last_voltage: float | None = None
        self._last_preflight: FlashPreflightReport | None = None
        self._last_outcome: FlashSessionOutcome | None = None
        self._checksum_verifier: Callable[[bytes], Any] | None = None
        self._expected_live_token: str = ""
        self._local_audit_blockers: list[str] = []
        self._op_started_at: float = 0.0

        self._closed = False
        self._signals_cleaned = False
        self._defer_signal_delete = False
        self._worker_running = False
        self._signal_lock = threading.Lock()
        self._last_emitted_state: tuple[FlashState, bool] | None = None
        self._last_progress_emit: tuple[FlashState, float, int | None] | None = None
        self._last_progress_state: FlashState | None = None
        self._last_progress_block: int | None = None
        self._operation_active = False
        self._current_state: FlashState = "idle"
        self._op_seq = 0
        self._worker_thread: threading.Thread | None = None
        self._pending_op_seq: int | None = None
        self._pending_result: Any = None
        self._pending_done = False
        self._last_start_error = ""

        self._signals = _FlashWorkerSignals()
        self._signals.state_changed.connect(
            self._handle_state_changed, Qt.ConnectionType.QueuedConnection
        )
        self._signals.progress.connect(
            self._handle_progress, Qt.ConnectionType.QueuedConnection
        )
        self._signals.preflight_finished.connect(
            self._handle_preflight_finished, Qt.ConnectionType.QueuedConnection
        )
        self._signals.op_finished.connect(
            self._handle_op_finished, Qt.ConnectionType.QueuedConnection
        )
        self._signals.identify_finished.connect(
            self._handle_identify_finished, Qt.ConnectionType.QueuedConnection
        )
        self._signals.eeprom_finished.connect(
            self._handle_eeprom_finished, Qt.ConnectionType.QueuedConnection
        )

        self._machine = FlashStateMachine(
            checksum_registry=checksum_registry,
            on_state_change=self._on_machine_state_change_threadsafe,
        )

        self.setWindowTitle("ECU Flasher")
        self.resize(900, 720)
        self.setMinimumSize(860, 620)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        # 0. Live bus conflict banner (hidden unless a conflict exists)
        self._bus_banner = QWidget(self)
        bus_row = QHBoxLayout(self._bus_banner)
        bus_row.setContentsMargins(6, 4, 6, 4)
        self.bus_conflict_label = QLabel("", self._bus_banner)
        self.bus_conflict_label.setWordWrap(True)
        self.disconnect_bus_btn = QPushButton(
            "Disconnect Live Telemetry & Stop Recording", self._bus_banner
        )
        self.disconnect_bus_btn.clicked.connect(self._on_disconnect_bus_clicked)
        bus_row.addWidget(self.bus_conflict_label, 1)
        bus_row.addWidget(self.disconnect_bus_btn)
        self._bus_banner.setVisible(False)
        root.addWidget(self._bus_banner)

        # 1. Compact ECU & connection header bar (PCMflash style)
        self.ecu_status_frame = QFrame(self)
        self.ecu_status_frame.setFrameShape(QFrame.Shape.StyledPanel)
        self.ecu_status_frame.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        ecu_outer = QVBoxLayout(self.ecu_status_frame)
        ecu_outer.setContentsMargins(12, 8, 12, 8)
        ecu_outer.setSpacing(4)

        ecu_row = QHBoxLayout()
        ecu_row.setSpacing(14)

        self.ecu_id_badge = QLabel("ECU: Not probed", self.ecu_status_frame)
        self.ecu_id_badge.setStyleSheet(
            f"font-family: {MONO_CSS}; font-size: 13px; font-weight: 700;"
        )
        self.ecu_mode_badge = QLabel("Mode: --", self.ecu_status_frame)
        self.ecu_mode_badge.setStyleSheet(f"font-family: {MONO_CSS}; font-weight: 600;")
        self.ecu_vbat_badge = QLabel("VBAT: --", self.ecu_status_frame)
        self.ecu_vbat_badge.setStyleSheet(f"font-family: {MONO_CSS}; font-weight: 600;")

        self.settings_toggle_btn = QPushButton("Settings...", self.ecu_status_frame)
        self.settings_toggle_btn.setMinimumWidth(104)
        self.settings_toggle_btn.setToolTip(
            "Open adapter, flasher backend, backup directory, and recovery settings."
        )
        self.settings_toggle_btn.clicked.connect(self.open_settings_dialog)

        ecu_row.addWidget(self.ecu_id_badge)
        ecu_row.addWidget(self.ecu_mode_badge)
        ecu_row.addWidget(self.ecu_vbat_badge)
        ecu_row.addStretch(1)
        ecu_row.addWidget(self.settings_toggle_btn)
        ecu_outer.addLayout(ecu_row)

        self.connection_summary_label = QLabel("", self.ecu_status_frame)
        self.connection_summary_label.setProperty("role", "muted")
        self.connection_summary_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px;")
        ecu_outer.addWidget(self.connection_summary_label)
        root.addWidget(self.ecu_status_frame)

        # 1b. Dedicated modal settings dialog (Connection & Paths)
        self.settings_dialog = QDialog(self)
        self.settings_dialog.setWindowTitle("ECU Flasher Settings")
        self.settings_dialog.setModal(True)
        self.settings_dialog.resize(740, 300)
        self.settings_dialog.setMinimumWidth(660)
        sd_layout = QVBoxLayout(self.settings_dialog)
        sd_layout.setContentsMargins(14, 12, 14, 12)
        sd_layout.setSpacing(10)

        self.settings_panel = QGroupBox("Connection && Paths", self.settings_dialog)
        settings_form = QFormLayout(self.settings_panel)
        configure_form_layout(settings_form)
        settings_form.setContentsMargins(12, 10, 12, 10)
        settings_form.setVerticalSpacing(8)
        _btn_w = 128

        self.provider_combo = QComboBox(self.settings_panel)
        self.provider_combo.setMinimumHeight(24)
        self.provider_combo.currentIndexChanged.connect(self._on_provider_changed)
        settings_form.addRow("Flasher Provider:", self.provider_combo)

        self.provider_info_label = QLabel("", self.settings_panel)
        self.provider_info_label.setProperty("role", "muted")
        self.provider_info_label.setWordWrap(True)
        self.provider_info_label.setMinimumHeight(34)
        self.provider_info_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum
        )
        settings_form.addRow("Capabilities:", self.provider_info_label)

        self.transport_combo = QComboBox(self.settings_panel)
        self.transport_combo.setMinimumHeight(24)
        self.transport_combo.currentIndexChanged.connect(self._on_config_changed)
        self.channel_edit = QLineEdit(self.settings_panel)
        self.channel_edit.setMinimumHeight(24)
        self.channel_edit.setText(self._default_channel)
        self.channel_edit.setPlaceholderText("e.g. PCAN_USBBUS1")
        self.channel_edit.setMinimumWidth(180)
        self.channel_edit.textChanged.connect(self._on_config_changed)
        transport_row = QHBoxLayout()
        transport_row.setSpacing(8)
        transport_row.addWidget(self.transport_combo, 2)
        transport_row.addWidget(QLabel("Channel:", self.settings_panel))
        transport_row.addWidget(self.channel_edit, 1)
        settings_form.addRow("Transport:", transport_row)

        self.backup_dir_edit = QLineEdit(self.settings_panel)
        self.backup_dir_edit.setMinimumHeight(24)
        self.backup_dir_edit.setText(str(Path(backup_dir)) if backup_dir is not None else "")
        self.backup_dir_edit.setPlaceholderText("Directory for mandatory automatic readback backups")
        self.backup_dir_edit.textChanged.connect(self._on_config_changed)
        self.browse_backup_btn = QPushButton("Browse...", self.settings_panel)
        self.browse_backup_btn.setMinimumWidth(_btn_w)
        self.browse_backup_btn.setMinimumHeight(24)
        self.browse_backup_btn.clicked.connect(self._on_browse_backup_dir)
        backup_row = QHBoxLayout()
        backup_row.setSpacing(8)
        backup_row.addWidget(self.backup_dir_edit, 1)
        backup_row.addWidget(self.browse_backup_btn)
        settings_form.addRow("Backup Folder:", backup_row)

        self.recovery_backup_label = QLabel("No recovery backup selected", self.settings_panel)
        self.recovery_backup_label.setProperty("role", "muted")
        self.recovery_backup_label.setWordWrap(False)
        self.recovery_backup_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        self.browse_recovery_btn = QPushButton("Select Backup...", self.settings_panel)
        self.browse_recovery_btn.setMinimumWidth(_btn_w)
        self.browse_recovery_btn.setMinimumHeight(24)
        self.browse_recovery_btn.clicked.connect(self._on_browse_recovery_backup)
        recovery_row = QHBoxLayout()
        recovery_row.setSpacing(8)
        recovery_row.addWidget(self.recovery_backup_label, 1)
        recovery_row.addWidget(self.browse_recovery_btn)
        settings_form.addRow("Recovery Backup:", recovery_row)

        self.preflight_op_combo = QComboBox(self.settings_panel)
        self.preflight_op_combo.setMinimumHeight(24)
        self.preflight_op_combo.addItem("Preflight: Write", "write")
        self.preflight_op_combo.addItem("Preflight: Recovery", "recovery")
        self.preflight_btn = QPushButton("Run Live Preflight", self.settings_panel)
        self.preflight_btn.setMinimumWidth(_btn_w)
        self.preflight_btn.setMinimumHeight(24)
        preflight_row = QHBoxLayout()
        preflight_row.setSpacing(8)
        preflight_row.addWidget(self.preflight_op_combo)
        preflight_row.addWidget(self.preflight_btn)
        preflight_row.addStretch(1)
        settings_form.addRow("Manual Preflight:", preflight_row)

        sd_layout.addWidget(self.settings_panel)
        sd_buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self.settings_dialog)
        self.settings_close_btn = sd_buttons.button(QDialogButtonBox.StandardButton.Close)
        assert self.settings_close_btn is not None
        self.settings_close_btn.setAutoDefault(False)
        self.settings_close_btn.setDefault(False)
        self.settings_close_btn.clicked.connect(self.settings_dialog.accept)
        sd_layout.addWidget(sd_buttons)

        # 2. Target ROM image card with automatic instant validation badges
        rom_box = QGroupBox("ROM Image", self)
        rom_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        rom_layout = QVBoxLayout(rom_box)
        rom_layout.setContentsMargins(12, 8, 12, 8)
        rom_layout.setSpacing(6)

        file_row = QHBoxLayout()
        file_row.setSpacing(8)
        self.image_path_edit = QLineEdit(rom_box)
        self.image_path_edit.setReadOnly(True)
        self.image_path_edit.setPlaceholderText(
            "Select a .bin ROM image (or open one in ROM Editor) to verify, compare, or write"
        )
        self.browse_image_btn = QPushButton("Browse ROM...", rom_box)
        self.browse_image_btn.setMinimumWidth(_btn_w)
        self.browse_image_btn.clicked.connect(self._on_browse_image)
        file_row.addWidget(self.image_path_edit, 1)
        file_row.addWidget(self.browse_image_btn)
        rom_layout.addLayout(file_row)

        self.rom_status_label = QLabel("", rom_box)
        self.rom_status_label.setProperty("role", "muted")
        self.rom_status_label.setWordWrap(True)
        rom_layout.addWidget(self.rom_status_label)

        checks_row = QHBoxLayout()
        checks_row.setSpacing(12)
        self.check_size_badge = QLabel("Size: --", rom_box)
        self.check_id_badge = QLabel("ROM ID: --", rom_box)
        self.check_checksum_badge = QLabel("Checksums: --", rom_box)
        self.check_vbat_badge = QLabel("VBAT: --", rom_box)
        for badge in (
            self.check_size_badge,
            self.check_id_badge,
            self.check_checksum_badge,
            self.check_vbat_badge,
        ):
            badge.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px; font-weight: 600;")
            checks_row.addWidget(badge)
        checks_row.addStretch(1)
        rom_layout.addLayout(checks_row)
        root.addWidget(rom_box)

        # 3. Primary PCMflash-style 4-button action bar + secondary utilities row
        primary_row = QHBoxLayout()
        primary_row.setSpacing(10)
        self.identify_btn = QPushButton("Identify ECU", self)
        self.identify_btn.setToolTip(
            "Probe ECU ROM ID, MCU size, bootloader state, and battery voltage."
        )
        self.read_btn = QPushButton("Read ROM", self)
        self.read_btn.setToolTip("Read full ECU flash image and save it to disk.")
        self.write_btn = QPushButton("Write ROM", self)
        self.write_btn.setProperty("danger", "true")
        self.write_btn.setToolTip(
            "Run live preflight and flash the selected ROM image to the ECU."
        )
        self.recover_btn = QPushButton("Recover ECU", self)
        self.recover_btn.setProperty("danger", "true")
        self.recover_btn.setToolTip(
            "Recover an ECU stuck in low-ROM bootloader using a verified stock backup."
        )
        for btn in (self.identify_btn, self.read_btn, self.write_btn, self.recover_btn):
            btn.setMinimumHeight(40)
            f = btn.font()
            f.setBold(True)
            btn.setFont(f)
            primary_row.addWidget(btn, 1)
        root.addLayout(primary_row)

        tools_row = QHBoxLayout()
        tools_row.setSpacing(8)
        self.read_eeprom_btn = QPushButton("Read EEPROM", self)
        self.read_eeprom_btn.setToolTip(
            "Read the 4 KiB Serial EEPROM mirror via CAN (0xFFFE0000 on SH7058, 0xFFF50000 on SH7059)."
        )
        self.verify_btn = QPushButton("Verify ECU", self)
        self.compare_btn = QPushButton("Compare ECU", self)
        self.open_readback_btn = QPushButton("Open Readback...", self)
        self.open_readback_btn.setEnabled(False)
        self.preflight_details_btn = QPushButton("Preflight Details", self)
        self.preflight_details_btn.setCheckable(True)
        self.preflight_details_btn.setChecked(False)
        self.preflight_details_btn.toggled.connect(self._on_preflight_details_toggled)

        for btn in (
            self.read_eeprom_btn,
            self.verify_btn,
            self.compare_btn,
            self.open_readback_btn,
        ):
            tools_row.addWidget(btn)
        tools_row.addStretch(1)
        tools_row.addWidget(self.preflight_details_btn)
        root.addLayout(tools_row)

        # 4. Write Safety section (all fail-closed controls neatly grouped)
        safety_box = QGroupBox("Write Safety", self)
        safety_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        safety_layout = QVBoxLayout(safety_box)
        safety_layout.setContentsMargins(12, 8, 12, 8)
        safety_layout.setSpacing(8)

        toggles_row = QHBoxLayout()
        toggles_row.setSpacing(14)
        self.read_only_checkbox = QCheckBox("Read-Only Mode", safety_box)
        self.read_only_checkbox.setChecked(True)
        self.read_only_checkbox.setToolTip("Fail-closed lock that blocks all live flash writes.")
        self.dry_run_checkbox = QCheckBox("Dry-Run / Simulate", safety_box)
        self.dry_run_checkbox.setChecked(True)
        self.dry_run_checkbox.setToolTip("Simulate write without erasing or modifying ECU flash.")
        self.auto_backup_checkbox = QCheckBox("Auto-Backup", safety_box)
        self.auto_backup_checkbox.setChecked(True)
        self.auto_backup_checkbox.setToolTip(
            "Automatically read and save a verified stock backup before flashing."
        )
        toggles_row.addWidget(self.read_only_checkbox)
        toggles_row.addWidget(self.dry_run_checkbox)
        toggles_row.addWidget(self.auto_backup_checkbox)
        toggles_row.addStretch(1)
        toggles_row.addWidget(QLabel("Min VBAT:", safety_box))
        self.min_voltage_spin = QDoubleSpinBox(safety_box)
        self.min_voltage_spin.setLocale(QLocale.c())
        self.min_voltage_spin.setRange(10.5, 14.0)
        self.min_voltage_spin.setSingleStep(0.1)
        self.min_voltage_spin.setDecimals(1)
        self.min_voltage_spin.setSuffix(" V")
        self.min_voltage_spin.setValue(11.8)
        self.min_voltage_spin.setToolTip(
            "Minimum battery voltage gate before flashing (11.8 V recommended in-vehicle; "
            "Hitachi ECU silicon floor is ~10.5 V for stabilized bench power supplies)."
        )
        toggles_row.addWidget(self.min_voltage_spin)
        safety_layout.addLayout(toggles_row)

        modes_row = QHBoxLayout()
        modes_row.setSpacing(10)
        modes_row.addWidget(QLabel("Write Mode:", safety_box))
        self.write_mode_combo = QComboBox(safety_box)
        self.write_mode_combo.addItem("Block Write (Changed Blocks)", "block")
        self.write_mode_combo.addItem("Full Write (All Blocks)", "full")
        modes_row.addWidget(self.write_mode_combo)
        modes_row.addSpacing(8)
        self.write_readiness_label = QLabel("", safety_box)
        self.write_readiness_label.setWordWrap(True)
        self.write_readiness_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px;")
        modes_row.addWidget(self.write_readiness_label, 1)
        safety_layout.addLayout(modes_row)

        confirm_row = QHBoxLayout()
        confirm_row.setSpacing(10)
        self.confirm_checkbox = QCheckBox(
            "Stable power supply, ignition ON, engine OFF",
            safety_box,
        )
        self.confirm_checkbox.setChecked(False)
        self.confirm_token_edit = QLineEdit(safety_box)
        self.confirm_token_edit.setMinimumWidth(240)
        self.confirm_token_edit.setPlaceholderText("Confirmation token (auto-shown after Identify + ROM)")
        self.confirm_token_edit.textChanged.connect(self._on_confirmation_changed)
        self.confirm_checkbox.toggled.connect(self._on_confirmation_changed)
        confirm_row.addWidget(self.confirm_checkbox)
        confirm_row.addWidget(self.confirm_token_edit, 1)
        safety_layout.addLayout(confirm_row)

        self.read_only_checkbox.toggled.connect(self._on_config_changed)
        self.dry_run_checkbox.toggled.connect(self._on_config_changed)
        self.auto_backup_checkbox.toggled.connect(self._on_config_changed)
        self.write_mode_combo.currentIndexChanged.connect(self._on_config_changed)
        self.preflight_op_combo.currentIndexChanged.connect(self._on_config_changed)
        self.min_voltage_spin.valueChanged.connect(self._on_min_voltage_changed)

        root.addWidget(safety_box)

        # 5. Collapsible detailed Preflight checklist table (hidden until populated/expanded)
        self.preflight_table = QTableWidget(0, 3, self)
        self.preflight_table.setHorizontalHeaderLabels(["Gate", "Status", "Detail"])
        self.preflight_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.preflight_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.preflight_table.setAlternatingRowColors(True)
        self.preflight_table.verticalHeader().setVisible(False)
        self.preflight_table.verticalHeader().setDefaultSectionSize(22)
        hdr = self.preflight_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.preflight_table.setMinimumHeight(180)
        self.preflight_table.setMaximumHeight(252)
        self.preflight_table.setVisible(False)
        root.addWidget(self.preflight_table)

        # 6. Progress, Abort, and always-visible session log
        self.abort_btn = QPushButton("Abort", self)
        self.abort_btn.setEnabled(False)
        self.clear_log_btn = QPushButton("Clear Log", self)
        self.clear_log_btn.clicked.connect(lambda: self.log_box.clear())
        self._close_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        self.close_btn = self._close_box.button(QDialogButtonBox.StandardButton.Close)
        assert self.close_btn is not None

        # Disable autoDefault on every button so Return inside QLineEdit never triggers an action.
        for btn in (
            self.disconnect_bus_btn,
            self.settings_toggle_btn,
            self.identify_btn,
            self.browse_image_btn,
            self.browse_backup_btn,
            self.browse_recovery_btn,
            self.preflight_btn,
            self.preflight_details_btn,
            self.read_btn,
            self.read_eeprom_btn,
            self.verify_btn,
            self.compare_btn,
            self.write_btn,
            self.recover_btn,
            self.open_readback_btn,
            self.abort_btn,
            self.clear_log_btn,
            self.close_btn,
        ):
            btn.setAutoDefault(False)
            btn.setDefault(False)

        self.identify_btn.clicked.connect(self._on_identify_clicked)
        self.preflight_btn.clicked.connect(self._on_preflight_clicked)
        self.read_btn.clicked.connect(self._on_read_clicked)
        self.read_eeprom_btn.clicked.connect(self._on_read_eeprom_clicked)
        self.verify_btn.clicked.connect(self._on_verify_clicked)
        self.compare_btn.clicked.connect(self._on_compare_clicked)
        self.write_btn.clicked.connect(self._on_write_clicked)
        self.recover_btn.clicked.connect(self._on_recover_clicked)
        self.open_readback_btn.clicked.connect(self._on_open_readback_clicked)
        self.abort_btn.clicked.connect(self.request_abort)
        self.close_btn.clicked.connect(self.accept)

        prog_row = QHBoxLayout()
        prog_row.setSpacing(8)
        self.state_label = QLabel("State: IDLE", self)
        self.state_label.setStyleSheet(f"font-family: {MONO_CSS}; font-weight: 600;")
        self.progress_bar = QProgressBar(self)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat("%p%")
        prog_row.addWidget(self.state_label)
        prog_row.addWidget(self.progress_bar, 1)
        prog_row.addWidget(self.abort_btn)
        prog_row.addWidget(self.clear_log_btn)
        root.addLayout(prog_row)

        self.log_box = QPlainTextEdit(self)
        self.log_box.setReadOnly(True)
        self.log_box.setPlaceholderText("Flash session log will appear here...")
        self.log_box.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px;")
        self.log_box.setMaximumBlockCount(2000)
        self.log_box.setMinimumHeight(96)
        root.addWidget(self.log_box, 1)
        root.addWidget(self._close_box)

        self._refresh_target_display()
        self.refresh_providers()
        self._refresh_bus_conflict_banner()
        self._run_local_image_audit()
        self._sync_controls()

    @property
    def state_machine(self) -> FlashStateMachine:
        return self._machine

    @property
    def has_deferred_worker_cleanup(self) -> bool:
        with self._signal_lock:
            return self._defer_signal_delete

    @property
    def is_operation_active(self) -> bool:
        return self._operation_active or self._machine.is_active

    @property
    def last_backup_path(self) -> Path | None:
        return self._last_backup_path

    @property
    def last_read_bytes(self) -> bytes | None:
        return self._last_read_bytes

    @property
    def last_read_path(self) -> Path | None:
        return self._last_read_path

    def set_checksum_verifier(self, verifier: Callable[[bytes], Any] | None) -> None:
        self._checksum_verifier = verifier
        self._invalidate_confirmation_and_preflight(clear_token=False)
        self._run_local_image_audit()

    def open_settings_dialog(self) -> None:
        self.settings_dialog.open()
        self.settings_dialog.raise_()
        self.settings_dialog.activateWindow()

    def _on_preflight_details_toggled(self, checked: bool) -> None:
        self.preflight_table.setVisible(bool(checked))
        if checked:
            hint_h = self.sizeHint().height()
            if self.height() < hint_h:
                self.resize(self.width(), min(920, hint_h))

    def _on_confirmation_changed(self, *_args: Any) -> None:
        self._refresh_token_indicator()
        self._refresh_write_readiness()

    def _invalidate_confirmation_and_preflight(self, *, clear_token: bool = True) -> None:
        self._last_preflight = None
        self.preflight_table.setRowCount(0)
        self.preflight_details_btn.setText("Preflight Details")
        self.confirm_checkbox.blockSignals(True)
        self.confirm_checkbox.setChecked(False)
        self.confirm_checkbox.blockSignals(False)
        if clear_token:
            self.confirm_token_edit.blockSignals(True)
            self.confirm_token_edit.clear()
            self.confirm_token_edit.blockSignals(False)
        self._update_token_placeholder()

    def _update_token_placeholder(self) -> None:
        token = self._active_expected_token()
        if token:
            self.confirm_token_edit.setPlaceholderText(f"Type {token}")
        else:
            self.confirm_token_edit.setPlaceholderText(
                "Confirmation token (auto-shown after Identify + ROM)"
            )

    def _active_expected_token(self) -> str:
        if self._last_preflight is not None and self._last_preflight.expected_token:
            return self._last_preflight.expected_token.strip()
        return self._expected_live_token

    def _on_config_changed(self, *_args: Any) -> None:
        self._invalidate_confirmation_and_preflight(clear_token=True)
        self._refresh_connection_summary()
        self._run_local_image_audit()
        self._refresh_token_indicator()
        self._sync_controls()

    def _on_min_voltage_changed(self, *_args: Any) -> None:
        self._refresh_ecu_status_badges(self._last_identity, self._last_voltage)
        self._on_config_changed()

    def _refresh_connection_summary(self) -> None:
        prov = self.selected_provider()
        if prov is None:
            self.connection_summary_label.setText("No backend")
            return
        pid = prov.provider_id
        short_name = {
            "hitachi.can_native": "Hitachi CAN",
            "nisprog.sh705x": "nisprog K-Line",
            "j2534.uds": "UDS CAN",
        }.get(pid, prov.display_name)
        ch = self.channel_edit.text().strip()
        bdir = self.backup_dir_edit.text().strip()
        parts = [f"Adapter: {short_name}"]
        if ch:
            parts.append(ch)
        if bdir:
            parts.append(f"Backups: {bdir}")
        self.connection_summary_label.setText(" · ".join(parts))

    def _set_audit_badge(
        self, label: QLabel, text: str, state: str, tooltip: str = ""
    ) -> None:
        colors = {
            "ok": "#34D399",
            "warn": "#FBBF24",
            "bad": "#F87171",
            "muted": "",
        }
        color = colors.get(state, "")
        color_css = f" color: {color};" if color else ""
        label.setText(text)
        label.setToolTip(tooltip)
        label.setStyleSheet(
            f"font-family: {MONO_CSS}; font-size: 11px; font-weight: 600;{color_css}"
        )

    def _run_local_image_audit(self) -> None:
        """Instant offline check of target ROM (size, ID, checksums, VBAT) without bus I/O."""
        blockers: list[str] = []
        prov = self.selected_provider()
        caps = provider_capabilities(prov) if prov is not None else None
        ident = self._last_identity
        img = self._target_image
        min_v = float(self.min_voltage_spin.value())

        # Compute expected token proactively once ECU and ROM are known.
        if ident is not None and img:
            sha_hex = hashlib.sha256(img).hexdigest()
            self._expected_live_token = expected_confirmation_token(
                ident.display_id, sha_hex, operation="write"
            )
        else:
            self._expected_live_token = ""
        self._update_token_placeholder()

        # 1. VBAT check (independent of whether a ROM image is loaded)
        eff_v = self._last_voltage
        if eff_v is None:
            self._set_audit_badge(
                self.check_vbat_badge,
                f"VBAT: -- (min {min_v:.1f}V)",
                "muted",
                "Click Identify ECU to read battery voltage.",
            )
        elif eff_v < min_v or eff_v > 15.5:
            self._set_audit_badge(
                self.check_vbat_badge,
                f"VBAT: {eff_v:.2f}V < {min_v:.1f}V" if eff_v < min_v else f"VBAT: {eff_v:.2f}V HIGH",
                "bad",
                f"Battery voltage {eff_v:.2f} V is outside safe range [{min_v:.1f}, 15.5] V.",
            )
            blockers.append(f"VBAT {eff_v:.2f} V < {min_v:.1f} V")
        else:
            self._set_audit_badge(
                self.check_vbat_badge,
                f"VBAT: {eff_v:.2f}V OK",
                "ok",
                f"Battery voltage {eff_v:.2f} V within [{min_v:.1f}, 15.5] V.",
            )

        if not img:
            self._set_audit_badge(self.check_size_badge, "Size: --", "muted")
            self._set_audit_badge(self.check_id_badge, "ROM ID: --", "muted")
            self._set_audit_badge(self.check_checksum_badge, "Checksums: --", "muted")
            self._local_audit_blockers = blockers
            self._refresh_write_readiness()
            return

        # 2. Size check
        size_mib = f"{len(img) / (1024 * 1024):.2f} MiB" if len(img) >= 0x10000 else f"{len(img)} B"
        size_ok = True
        size_reason = ""
        if ident is not None and ident.rom_size > 0 and len(img) != ident.rom_size:
            size_ok = False
            size_reason = f"Image {len(img)} B != ECU {ident.rom_size} B"
        elif caps is not None and caps.expected_rom_sizes and len(img) not in caps.expected_rom_sizes:
            size_ok = False
            size_reason = f"Image {len(img)} B not supported by provider"
        elif self._rom_definition is not None and self._rom_definition.rom_id.file_size > 0:
            if len(img) != self._rom_definition.rom_id.file_size:
                size_ok = False
                size_reason = f"Image {len(img)} B != definition {self._rom_definition.rom_id.file_size} B"
        if size_ok:
            self._set_audit_badge(self.check_size_badge, f"Size: {size_mib} OK", "ok")
        else:
            self._set_audit_badge(self.check_size_badge, f"Size: MISMATCH", "bad", size_reason)
            blockers.append(size_reason)

        # 3. ROM ID check
        if self._rom_definition is None:
            self._set_audit_badge(
                self.check_id_badge,
                "ROM ID: Unmatched",
                "bad",
                "No ROM definition matched this image.",
            )
            blockers.append("ROM definition unmatched")
        else:
            xmlid = self._rom_definition.rom_id.xmlid
            id_matches_bytes = self._rom_definition.match_image(img)
            if not id_matches_bytes:
                self._set_audit_badge(
                    self.check_id_badge,
                    f"ROM ID: {xmlid} CORRUPT",
                    "bad",
                    "Embedded internal ROM ID bytes do not match definition.",
                )
                blockers.append("embedded ROM ID mismatch")
            elif ident is None:
                self._set_audit_badge(
                    self.check_id_badge,
                    f"ROM ID: {xmlid}",
                    "warn",
                    "Definition matched; click Identify ECU to verify against target ECU.",
                )
            elif ident.in_bootloader and not (ident.rom_id or ident.ecu_id):
                self._set_audit_badge(
                    self.check_id_badge,
                    f"ROM ID: {xmlid} (low-ROM)",
                    "warn",
                    "ECU is in low-ROM bootloader; use Recover ECU.",
                )
            else:
                ecu_tag = ident.rom_id or ident.ecu_id
                if _ids_compatible(ecu_tag, xmlid):
                    self._set_audit_badge(
                        self.check_id_badge,
                        f"ROM ID: {xmlid} OK",
                        "ok",
                        f"Matches ECU ({ident.display_id}).",
                    )
                else:
                    self._set_audit_badge(
                        self.check_id_badge,
                        f"ROM ID: {xmlid} != {ecu_tag}",
                        "bad",
                        f"Target image ({xmlid}) does not match ECU ({ecu_tag}).",
                    )
                    blockers.append(f"ROM ID {xmlid} != ECU {ecu_tag}")

        # 4. Checksums check (same immutable low-ROM rule as FlashStateMachine)
        prot_end = max(0, int(caps.protected_prefix_bytes)) if caps is not None else 0
        cs_report: ChecksumReport | None = None
        cs_bool: bool | None = None
        cs_err = ""
        try:
            if self._checksum_verifier is not None:
                vres = self._checksum_verifier(img)
                if isinstance(vres, ChecksumReport):
                    cs_report = vres
                elif isinstance(vres, bool):
                    cs_bool = vres
            elif self._rom_definition is not None and self._rom_definition.checksum_layout is not None:
                cs_report = verify_rom_definition_checksums(img, self._rom_definition)
        except Exception as exc:
            cs_err = str(exc)

        if cs_err:
            self._set_audit_badge(self.check_checksum_badge, "Checksums: ERROR", "bad", cs_err)
            blockers.append(f"checksum error: {cs_err}")
        elif cs_report is not None:
            writable_bad = [d for d in cs_report.mismatches if d.field >= prot_end]
            ignored_low = [d for d in cs_report.mismatches if d.field < prot_end]
            writable_total = sum(1 for d in cs_report.domains if d.field >= prot_end)
            if writable_total <= 0:
                self._set_audit_badge(
                    self.check_checksum_badge,
                    "Checksums: 0 domains",
                    "bad",
                    "No writable checksum domains verified.",
                )
                blockers.append("0 writable checksum domains")
            elif not writable_bad:
                tip = (
                    f"{cs_report.layout_key}: {writable_total} writable domain(s) valid"
                    + (
                        f"; ignored immutable low-ROM < 0x{prot_end:X}: "
                        + ", ".join(f"{d.key}={d.stored:#x}/{d.calculated:#x}" for d in ignored_low)
                        if ignored_low
                        else ""
                    )
                )
                suffix = f" ({writable_total}/{writable_total})"
                self._set_audit_badge(
                    self.check_checksum_badge, f"Checksums: OK{suffix}", "ok", tip
                )
            else:
                bad_str = ", ".join(f"{d.key}" for d in writable_bad)
                self._set_audit_badge(
                    self.check_checksum_badge,
                    f"Checksums: BAD ({bad_str})",
                    "bad",
                    "Writable checksum mismatch: "
                    + ", ".join(f"{d.key}={d.stored:#x}/{d.calculated:#x}" for d in writable_bad),
                )
                blockers.append(f"checksum mismatch ({bad_str})")
        elif cs_bool is True:
            self._set_audit_badge(self.check_checksum_badge, "Checksums: OK", "ok")
        elif cs_bool is False:
            self._set_audit_badge(self.check_checksum_badge, "Checksums: INVALID", "bad")
            blockers.append("checksums invalid")
        else:
            self._set_audit_badge(
                self.check_checksum_badge,
                "Checksums: No layout",
                "warn",
                "ROM definition has no checksum layout.",
            )

        self._local_audit_blockers = blockers
        self._refresh_write_readiness()

    def _refresh_write_readiness(self) -> None:
        if not self._target_image:
            self.write_readiness_label.setText("Select a ROM file to enable Write / Verify / Compare.")
            self.write_readiness_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px;")
            return
        if self._local_audit_blockers:
            msg = "Blocked: " + "; ".join(self._local_audit_blockers)
            self.write_readiness_label.setText(msg)
            self.write_readiness_label.setStyleSheet(
                f"font-family: {MONO_CSS}; font-size: 11px; font-weight: 600; color: #F87171;"
            )
            return
        if self.dry_run_checkbox.isChecked():
            self.write_readiness_label.setText("Dry-Run ready (simulates write without modifying ECU).")
            self.write_readiness_label.setStyleSheet(
                f"font-family: {MONO_CSS}; font-size: 11px; font-weight: 600; color: #34D399;"
            )
            return
        todo: list[str] = []
        if self.read_only_checkbox.isChecked():
            todo.append("uncheck Read-Only Mode")
        if not self.confirm_checkbox.isChecked():
            todo.append("confirm power/ignition")
        expected = self._active_expected_token()
        entered = self.confirm_token_edit.text().strip()
        if expected and entered != expected:
            todo.append(f"type {expected}")
        elif not expected and not entered:
            todo.append("identify ECU for token")
        if todo:
            self.write_readiness_label.setText("Live write needs: " + ", ".join(todo))
            self.write_readiness_label.setStyleSheet(
                f"font-family: {MONO_CSS}; font-size: 11px; font-weight: 600; color: #FBBF24;"
            )
        else:
            self.write_readiness_label.setText("Live write READY (click Write ROM to flash).")
            self.write_readiness_label.setStyleSheet(
                f"font-family: {MONO_CSS}; font-size: 11px; font-weight: 600; color: #34D399;"
            )

    def _refresh_token_indicator(self) -> None:
        expected = self._active_expected_token()
        entered = self.confirm_token_edit.text().strip()
        if expected and entered == expected:
            self.confirm_token_edit.setStyleSheet("border: 1px solid #34D399;")
        elif expected and entered:
            self.confirm_token_edit.setStyleSheet("border: 1px solid #FBBF24;")
        else:
            self.confirm_token_edit.setStyleSheet("")

    def _refresh_ecu_status_badges(
        self,
        ident: FlashEcuIdentity | None,
        voltage: float | None = None,
    ) -> None:
        self._last_identity = ident
        eff_v = (
            voltage
            if voltage is not None
            else (ident.battery_voltage if ident is not None else None)
        )
        if eff_v is not None:
            self._last_voltage = eff_v
        if ident is None:
            self.ecu_id_badge.setText("ECU: Not probed")
            self.ecu_id_badge.setToolTip("")
            self.ecu_mode_badge.setText("Mode: --")
            self.ecu_mode_badge.setStyleSheet(f"font-family: {MONO_CSS};")
        else:
            size_part = (
                f" · {ident.rom_size / (1024 * 1024):.2f} MiB"
                if ident.rom_size > 0
                else ""
            )
            mcu_part = f" · {ident.mcu}" if ident.mcu else ""
            self.ecu_id_badge.setText(f"ECU: {ident.display_id}{mcu_part}{size_part}")
            tip_parts = [f"ECU ID: {ident.ecu_id or ident.display_id}"]
            if ident.rom_id:
                tip_parts.append(f"ROM ID: {ident.rom_id}")
            for k, v in (ident.extra or {}).items():
                tip_parts.append(f"{k}: {v}")
            self.ecu_id_badge.setToolTip("\n".join(tip_parts))
            if ident.in_bootloader:
                self.ecu_mode_badge.setText("Mode: LOW-ROM BOOTLOADER")
                self.ecu_mode_badge.setStyleSheet(
                    f"font-family: {MONO_CSS}; font-weight: 600; color: #F87171;"
                )
            else:
                self.ecu_mode_badge.setText("Mode: Application")
                self.ecu_mode_badge.setStyleSheet(
                    f"font-family: {MONO_CSS}; font-weight: 600; color: #34D399;"
                )
        if eff_v is None:
            self.ecu_vbat_badge.setText("VBAT: --")
            self.ecu_vbat_badge.setStyleSheet(f"font-family: {MONO_CSS}; font-weight: 600;")
        else:
            min_v = float(self.min_voltage_spin.value())
            if eff_v >= min_v:
                color = "#34D399"
                suffix = ""
            elif eff_v >= 11.0:
                color = "#FBBF24"
                suffix = f" (< {min_v:.1f}V)"
            else:
                color = "#F87171"
                suffix = " (LOW)"
            self.ecu_vbat_badge.setText(f"VBAT: {eff_v:.2f} V{suffix}")
            self.ecu_vbat_badge.setStyleSheet(
                f"font-family: {MONO_CSS}; font-weight: 600; color: {color};"
            )

    def _refresh_target_display(self) -> None:
        if not self._target_image:
            self.image_path_edit.clear()
            self.image_path_edit.setToolTip("")
            self.rom_status_label.setText("No ROM image selected.")
            return
        sha8 = hashlib.sha256(self._target_image).hexdigest()[:8].upper()
        lbl = self._target_label or f"ROM ({len(self._target_image)} bytes)"
        self.image_path_edit.setText(f"{lbl} [sha256={sha8}]")
        self.image_path_edit.setToolTip(f"{lbl} ({len(self._target_image)} bytes, sha256={sha8})")
        parts: list[str] = [f"Size: {len(self._target_image)} B", f"SHA-256: {sha8}"]
        if self._rom_definition is not None:
            parts.append(f"Definition: {self._rom_definition.rom_id.xmlid}")
        else:
            parts.append("Definition: unmatched (checksum/ID gates will fail-closed unless resolved)")
        if self._target_dirty:
            parts.append("WARNING: unsaved editor edits (save/export to recalculate checksums)")
        if self._target_mirror_mismatches > 0:
            parts.append(
                f"WARNING: {self._target_mirror_mismatches} mirrored copy mismatch(es) in editor ROM"
            )
        self.rom_status_label.setText(" | ".join(parts))

    def _bus_conflict_reason(self, prov: FlashProvider | None = None) -> str:
        if self._live_bus_conflict_provider is None:
            return ""
        eff_prov = prov if prov is not None else self.selected_provider()
        if eff_prov is not None:
            caps = provider_capabilities(eff_prov)
            if caps.supported_transports == ("simulated",):
                return ""
        try:
            return str(self._live_bus_conflict_provider() or "").strip()
        except Exception as exc:
            return f"unable to verify live bus state ({exc})"

    def _refresh_bus_conflict_banner(self, *, reason: str | None = None) -> None:
        eff_reason = self._bus_conflict_reason() if reason is None else reason
        has_conflict = bool(eff_reason)
        self._bus_banner.setVisible(has_conflict)
        if has_conflict:
            self.bus_conflict_label.setText(
                f"Live CAN bus conflict: {eff_reason}. Disconnect live telemetry and stop recording before flashing."
            )
            self.disconnect_bus_btn.setVisible(self._on_disconnect_live_bus is not None)
        else:
            self.bus_conflict_label.clear()

    def _on_disconnect_bus_clicked(self) -> None:
        if self._on_disconnect_live_bus is not None:
            try:
                self._on_disconnect_live_bus()
            except Exception as exc:
                self._append_log(f"Failed to disconnect live telemetry: {exc}")
        self._refresh_bus_conflict_banner()
        self._sync_controls()

    def _refresh_transport_combo(self, prov: FlashProvider | None) -> None:
        prev_tid = str(self.transport_combo.currentData() or "")
        self.transport_combo.blockSignals(True)
        self.transport_combo.clear()
        if prov is None:
            self.transport_combo.addItem("(No provider)", "")
        elif self._connection_factory is not None:
            self.transport_combo.addItem("Custom connection factory", "__custom__")
        else:
            caps = provider_capabilities(prov)
            if caps.supported_transports == ("simulated",):
                self.transport_combo.addItem("In-memory simulator", "simulated")
            elif self._transport_registry is not None:
                allowed = set(caps.supported_transports)
                for tp in self._transport_registry.providers():
                    if allowed and tp.provider_id not in allowed:
                        continue
                    label = (
                        tp.display_name
                        if tp.provider_id.lower() in tp.display_name.lower()
                        else f"{tp.display_name} ({tp.provider_id})"
                    )
                    self.transport_combo.addItem(label, tp.provider_id)
                if self.transport_combo.count() == 0:
                    self.transport_combo.addItem("(No compatible transport plugin)", "")
            else:
                self.transport_combo.addItem("(No transport configured)", "")
        for candidate in (prev_tid, self._default_transport_provider):
            if not candidate:
                continue
            matched = False
            for idx in range(self.transport_combo.count()):
                if str(self.transport_combo.itemData(idx) or "") == candidate:
                    self.transport_combo.setCurrentIndex(idx)
                    matched = True
                    break
            if matched:
                break
        self.transport_combo.blockSignals(False)

    def refresh_providers(self) -> None:
        current = self.selected_provider()
        prev_id = current.provider_id if current is not None else ""
        self.provider_combo.blockSignals(True)
        self.provider_combo.clear()
        for prov in self._registry.providers():
            self.provider_combo.addItem(
                f"{prov.display_name} ({prov.provider_id})",
                prov.provider_id,
            )
        if prev_id:
            self.select_provider(prev_id)
        self.provider_combo.blockSignals(False)
        self._on_provider_changed()

    def select_provider(self, provider_id: str) -> bool:
        target = provider_id.strip().lower()
        for idx in range(self.provider_combo.count()):
            if str(self.provider_combo.itemData(idx) or "").strip().lower() == target:
                prev_idx = self.provider_combo.currentIndex()
                self.provider_combo.setCurrentIndex(idx)
                if prev_idx == idx or self.provider_combo.signalsBlocked():
                    self._on_provider_changed()
                return True
        return False

    def selected_provider(self) -> FlashProvider | None:
        pid = self.provider_combo.currentData()
        if not pid:
            return None
        return self._registry.get(str(pid))

    def _on_provider_changed(self) -> None:
        prov = self.selected_provider()
        self._invalidate_confirmation_and_preflight(clear_token=True)
        self._refresh_transport_combo(prov)
        self._refresh_bus_conflict_banner()
        if prov is None:
            self.provider_info_label.setText("No FlashProvider plugins registered.")
            self._refresh_connection_summary()
            self._run_local_image_audit()
            self._sync_controls()
            return
        caps = provider_capabilities(prov)
        qual = "Bench-Qualified RW" if caps.write_hardware_qualified else "Read-Only / Unqualified RW"
        ecus = ", ".join(getattr(prov, "supported_ecus", ()) or ()) or "generic"
        trans = ", ".join(caps.supported_transports) or "custom"
        self.provider_info_label.setText(
            f"{qual} | ECUs: {ecus} | Transports: {trans} | Block: 0x{caps.block_size:X}"
            + (f" - {caps.notes}" if caps.notes else "")
        )
        self._refresh_connection_summary()
        self._run_local_image_audit()
        self._sync_controls()

    def set_target_image(
        self,
        image: bytes | bytearray,
        *,
        rom_definition: RomDefinition | None | Any = _UNSET,
        label: str = "",
        dirty: bool = False,
        mirror_mismatches: int = 0,
    ) -> None:
        self._target_image = bytes(image)
        if rom_definition is _UNSET or rom_definition is None:
            resolved: RomDefinition | None = None
            if self._target_image and self._rom_definition_resolver is not None:
                try:
                    resolved = self._rom_definition_resolver(self._target_image)
                except Exception:
                    resolved = None
            self._rom_definition = resolved
        else:
            self._rom_definition = rom_definition
        self._target_label = label or f"ROM ({len(self._target_image)} bytes)"
        self._target_dirty = bool(dirty)
        self._target_mirror_mismatches = int(mirror_mismatches)
        self._refresh_target_display()
        self._invalidate_confirmation_and_preflight(clear_token=True)
        self._run_local_image_audit()
        self._sync_controls()

    def current_policy(self) -> FlashPolicy:
        bdir_text = self.backup_dir_edit.text().strip()
        bdir = Path(bdir_text) if bdir_text else None
        return FlashPolicy(
            read_only=self.read_only_checkbox.isChecked(),
            dry_run=self.dry_run_checkbox.isChecked(),
            allow_unqualified_write=False,
            require_checksum=True,
            require_rom_id_match=True,
            require_size_match=True,
            require_readback_backup=self.auto_backup_checkbox.isChecked(),
            verify_after_write=True,
            min_battery_voltage=float(self.min_voltage_spin.value()),
            backup_dir=bdir,
        )

    def _refresh_recovery_backup_display(self) -> None:
        if self._last_backup_bytes is None:
            self.recovery_backup_label.setText("No recovery backup selected")
            return
        sha8 = hashlib.sha256(self._last_backup_bytes).hexdigest()[:8].upper()
        name = self._last_backup_path.name if self._last_backup_path is not None else "in-memory backup"
        defn = (
            self._last_backup_definition.rom_id.xmlid
            if self._last_backup_definition is not None
            else "unmatched"
        )
        self.recovery_backup_label.setText(
            f"{name} ({len(self._last_backup_bytes)} B, sha256={sha8}, def={defn})"
        )

    def _safe_resolve_definition(self, data: bytes) -> RomDefinition | None:
        if not data or self._rom_definition_resolver is None:
            return None
        try:
            return self._rom_definition_resolver(data)
        except Exception as exc:
            self._append_log(f"ROM definition resolver error: {exc}")
            return None

    def _sync_controls(self) -> None:
        active = self.is_operation_active
        ponr = self._machine.is_point_of_no_return or is_point_of_no_return_state(
            self._current_state
        )
        prov = self.selected_provider()
        caps = provider_capabilities(prov) if prov is not None else None
        has_img = bool(self._target_image)
        conflict_reason = self._bus_conflict_reason(prov)
        self._refresh_bus_conflict_banner(reason=conflict_reason)
        has_conflict = bool(conflict_reason)
        can_run = (not active) and (prov is not None) and (not has_conflict)

        for widget in (
            self.provider_combo,
            self.transport_combo,
            self.channel_edit,
            self.browse_image_btn,
            self.backup_dir_edit,
            self.browse_backup_btn,
            self.browse_recovery_btn,
            self.read_only_checkbox,
            self.dry_run_checkbox,
            self.auto_backup_checkbox,
            self.write_mode_combo,
            self.preflight_op_combo,
            self.min_voltage_spin,
            self.confirm_checkbox,
            self.confirm_token_edit,
        ):
            widget.setEnabled(not active)

        self.disconnect_bus_btn.setEnabled(not active)
        self.settings_toggle_btn.setEnabled(not active)
        self.identify_btn.setEnabled(can_run)
        self.preflight_btn.setEnabled(can_run)
        self.read_btn.setEnabled(can_run and bool(caps and caps.supports_read))
        has_eeprom = prov is not None and callable(getattr(prov, "read_eeprom", None))
        self.read_eeprom_btn.setVisible(has_eeprom)
        self.read_eeprom_btn.setEnabled(can_run and has_eeprom)
        self.verify_btn.setEnabled(can_run and has_img and bool(caps and caps.supports_verify))
        self.compare_btn.setEnabled(can_run and has_img and bool(caps and caps.supports_read))
        self.write_btn.setEnabled(can_run and has_img and bool(caps and caps.supports_write))
        self.recover_btn.setEnabled(can_run and bool(caps and caps.supports_recovery))
        self.open_readback_btn.setEnabled(
            (not active)
            and (self._on_rom_read is not None)
            and (self._last_read_path is not None)
            and (self._last_read_bytes is not None)
        )
        # Abort is enabled during active pre-erase/read/backup/verify phases, and locked once
        # real erasing/writing/recovering has started to avoid bricking the ECU.
        self.abort_btn.setEnabled(active and not ponr)
        if active and ponr:
            self.abort_btn.setToolTip(
                "Abort locked during active flash erase/write to prevent corrupting the ECU."
            )
        else:
            self.abort_btn.setToolTip("Cancel the current operation at the next safe checkpoint.")
        self.close_btn.setEnabled(not active)

    def _append_log(self, text: str) -> None:
        if not self._closed:
            self.log_box.appendPlainText(text)

    def _emit_safe(self, sig: Any, *args: Any) -> None:
        with self._signal_lock:
            if self._closed or self._signals_cleaned:
                return
            try:
                sig.emit(*args)
            except RuntimeError:
                pass

    def _on_machine_state_change_threadsafe(self, state: FlashState, active: bool) -> None:
        pair = (state, bool(active))
        with self._signal_lock:
            if self._last_emitted_state == pair:
                return
            self._last_emitted_state = pair
        self._emit_safe(self._signals.state_changed, state, bool(active))

    def _on_progress_threadsafe(self, prog: FlashProgress) -> None:
        now = time.monotonic()
        is_boundary = (
            prog.bytes_total <= 0
            or prog.bytes_done <= 0
            or prog.bytes_done >= prog.bytes_total
        )
        with self._signal_lock:
            last = self._last_progress_emit
            block_changed = (
                prog.block_index is not None
                and (last is None or last[2] != prog.block_index)
            )
            if (
                not is_boundary
                and not block_changed
                and last is not None
                and last[0] == prog.state
                and (now - last[1]) < 0.05
            ):
                return
            self._last_progress_emit = (prog.state, now, prog.block_index)
        self._emit_safe(self._signals.progress, prog)

    def _handle_state_changed(self, state: str, active: bool) -> None:
        if self._closed:
            return
        self._current_state = state  # type: ignore[assignment]
        self.state_label.setText(f"State: {state.upper()}")
        eff_active = bool(active) or self._operation_active
        if self._on_flashing_active_changed is not None:
            self._on_flashing_active_changed(eff_active)
        self._sync_controls()

    def _handle_progress(self, prog: FlashProgress) -> None:
        if self._closed:
            return
        state_changed = prog.state != self._current_state
        progress_state_changed = prog.state != self._last_progress_state
        block_changed = (
            prog.block_index is not None and prog.block_index != self._last_progress_block
        )
        self._current_state = prog.state
        self._last_progress_state = prog.state
        if prog.block_index is not None:
            self._last_progress_block = prog.block_index
        if state_changed:
            self.state_label.setText(f"State: {prog.state.upper()}")
        if prog.bytes_total > 0:
            pct = int(round(prog.fraction * 100.0))
            self.progress_bar.setValue(pct)
            elapsed = max(1e-6, time.monotonic() - self._op_started_at) if self._op_started_at > 0 else 0.0
            if prog.bytes_done > 0 and elapsed > 0.2:
                rate_kib = (prog.bytes_done / 1024.0) / elapsed
                done_kib = prog.bytes_done / 1024.0
                tot_kib = prog.bytes_total / 1024.0
                if prog.bytes_done < prog.bytes_total and rate_kib > 0.01:
                    eta_s = (tot_kib - done_kib) / rate_kib
                    self.progress_bar.setFormat(
                        f"%p%  ({done_kib:.1f} / {tot_kib:.1f} KiB, {rate_kib:.2f} KiB/s, ETA {eta_s:.0f}s)"
                    )
                else:
                    self.progress_bar.setFormat(
                        f"%p%  ({done_kib:.1f} / {tot_kib:.1f} KiB, {rate_kib:.2f} KiB/s)"
                    )
            else:
                self.progress_bar.setFormat("%p%")
        if prog.message and (
            progress_state_changed
            or block_changed
            or prog.bytes_total <= 0
            or prog.bytes_done <= 0
            or prog.bytes_done >= prog.bytes_total
        ):
            self._append_log(prog.message)
        if state_changed or (self._machine.is_point_of_no_return and self.abort_btn.isEnabled()):
            self._sync_controls()

    def _snapshot_transport_selection(self) -> tuple[str, str]:
        """Read transport combo and channel edit strictly on the Qt GUI thread."""
        tid = str(self.transport_combo.currentData() or "").strip()
        channel = self.channel_edit.text().strip()
        return tid, channel

    def _open_connection(
        self,
        provider: FlashProvider,
        *,
        transport_id: str,
        channel: str,
    ) -> tuple[Any, bool]:
        """Open a transport connection for ``provider`` returning ``(conn, owns_conn)`` (worker-safe)."""
        if self._connection_factory is not None:
            return self._connection_factory(provider), True
        caps = provider_capabilities(provider)
        if caps.supported_transports == ("simulated",):
            return None, False
        if not transport_id or self._transport_registry is None:
            raise RuntimeError(
                f"No compatible transport selected for {provider.provider_id!r}; "
                f"supported transports: {', '.join(caps.supported_transports) or 'none'}."
            )
        if not channel:
            raise RuntimeError(
                f"Transport {transport_id!r} requires a channel/device name (e.g. PCAN_USBBUS1 or serial port)."
            )
        try:
            tp = self._transport_registry.get(transport_id)
        except KeyError as exc:
            raise RuntimeError(f"Transport provider {transport_id!r} is not registered.") from exc
        if tp is None:
            raise RuntimeError(f"Transport provider {transport_id!r} is not registered.")
        can_bitrate = self._default_bitrate if self._default_bitrate >= 125_000 else 500_000
        if transport_id == "serial-kline":
            # Nissan SH705x K-Line / ISO 14230 runs at 10400 baud (not Subaru 4800 baud).
            cfg = TransportConfig(
                provider_id=transport_id,
                channel=channel,
                interface="iso14230",
                protocol="iso14230",
                bitrate=10_400,
                listen_only=False,
            )
        elif transport_id == "j2534":
            # Never forward a K-Line default interface or baudrate to CAN ISO-TP flashers.
            cfg = TransportConfig(
                provider_id=transport_id,
                channel=channel,
                interface="can",
                protocol="can",
                bitrate=can_bitrate,
                listen_only=False,
            )
        else:
            iface = self._default_interface if transport_id == self._default_transport_provider else ""
            if transport_id == "python-can":
                ch_u = channel.upper()
                if ch_u.startswith("PCAN_"):
                    iface = "pcan"
                elif channel.startswith("vcan"):
                    iface = "virtual" if self._default_interface.lower() == "virtual" else "socketcan"
                elif channel.startswith(("can", "slcan")):
                    iface = "socketcan"
            cfg = TransportConfig(
                provider_id=transport_id,
                channel=channel,
                interface=iface,
                protocol="can",
                bitrate=can_bitrate,
                listen_only=False,
                reset_channel=self._default_reset_channel if transport_id == "python-can" else False,
            )
        conn = tp.open(cfg)
        return conn, True

    def _close_connection(self, conn: Any, owns_conn: bool) -> None:
        if conn is not None and owns_conn:
            close_fn = getattr(conn, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    def _render_preflight(self, report: FlashPreflightReport) -> None:
        self._last_preflight = report
        if report.ecu_identity is not None or report.battery_voltage is not None:
            self._refresh_ecu_status_badges(report.ecu_identity, report.battery_voltage)
        self.preflight_table.setRowCount(len(report.checks))
        bold_font = QFont()
        bold_font.setBold(True)
        first_block_row: int | None = None
        for row, chk in enumerate(report.checks):
            status = "PASS" if chk.passed else ("BLOCK" if chk.blocking else "WARN")
            gate_item = QTableWidgetItem(chk.code)
            status_item = QTableWidgetItem(status)
            detail_item = QTableWidgetItem(chk.detail)
            detail_item.setToolTip(chk.detail)
            status_item.setFont(bold_font)
            status_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if status == "PASS":
                status_item.setForeground(QBrush(QColor("#34D399")))
            elif status == "WARN":
                status_item.setForeground(QBrush(QColor("#FBBF24")))
            else:
                if first_block_row is None:
                    first_block_row = row
                status_item.setForeground(QBrush(QColor("#F87171")))
                row_bg = QBrush(QColor(248, 113, 113, 28))
                gate_item.setBackground(row_bg)
                status_item.setBackground(row_bg)
                detail_item.setBackground(row_bg)
            self.preflight_table.setItem(row, 0, gate_item)
            self.preflight_table.setItem(row, 1, status_item)
            self.preflight_table.setItem(row, 2, detail_item)
        if first_block_row is not None:
            blk_item = self.preflight_table.item(first_block_row, 0)
            if blk_item is not None:
                self.preflight_table.scrollToItem(blk_item)
        total = len(report.checks)
        n_block = len(report.blocking_failures)
        if n_block > 0:
            self.preflight_details_btn.setText(f"Preflight: {n_block} BLOCK")
            self.preflight_details_btn.setChecked(True)
        elif total > 0:
            self.preflight_details_btn.setText(f"Preflight: {total}/{total} PASS")
        else:
            self.preflight_details_btn.setText("Preflight Details")
        if report.expected_token:
            self.confirm_token_edit.setPlaceholderText(f"Type {report.expected_token}")
        self._run_local_image_audit()
        self._refresh_token_indicator()

    def _log_compare_report(self, report: FlashCompareReport) -> None:
        self._append_log(
            f"Compare SHA-256: ecu={report.ecu_sha256[:12]} ({report.ecu_size} B) vs "
            f"image={report.image_sha256[:12]} ({report.image_size} B)"
        )
        if report.identical:
            return
        self._append_log(
            f"Differing bytes: {report.differing_bytes} across blocks: "
            + ", ".join(str(b) for b in report.differing_blocks)
        )
        for region in report.diff_regions[:32]:
            end = region.offset + region.length
            self._append_log(
                f"  diff 0x{region.offset:06X}..0x{end:06X} ({region.length} B, block {region.block_index})"
            )
        if len(report.diff_regions) > 32:
            self._append_log(
                f"  ... {len(report.diff_regions) - 32} additional region(s) omitted from log"
            )
        if report.diff_regions_truncated:
            self._append_log("  (diff region list truncated at 256 contiguous runs)")

    def _begin_worker(
        self,
        *,
        operation: FlashOperation,
        is_preflight: bool,
        target_fn: Callable[[], Any],
    ) -> int:
        self._op_seq += 1
        seq = self._op_seq
        self._operation_active = True
        self._pending_op_seq = seq
        self._pending_result = None
        self._pending_done = False
        self._op_started_at = time.monotonic()
        self.progress_bar.setFormat("%p%")
        self.progress_bar.setValue(0)
        if is_preflight:
            self._current_state = "preflight"
            self.state_label.setText("State: PREFLIGHT")
        if self._on_flashing_active_changed is not None:
            self._on_flashing_active_changed(True)
        self._sync_controls()

        with self._signal_lock:
            self._last_emitted_state = None
            self._last_progress_emit = None
            self._worker_running = True
        self._last_progress_state = None
        self._last_progress_block = None

        def _runner() -> None:
            try:
                try:
                    res = target_fn()
                except Exception as exc:
                    if is_preflight:
                        res = None
                        self._emit_safe(
                            self._signals.progress,
                            FlashProgress(state="error", message=f"Preflight error: {exc}"),
                        )
                    else:
                        res = FlashSessionOutcome(
                            ok=False,
                            operation=operation,
                            state="error",
                            error=str(exc),
                        )
                if is_preflight:
                    self._emit_safe(self._signals.preflight_finished, seq, res)
                else:
                    self._emit_safe(self._signals.op_finished, seq, res)
            finally:
                with self._signal_lock:
                    self._worker_running = False
                    if self._defer_signal_delete:
                        try:
                            self._signals.worker_exited.emit()
                        except RuntimeError:
                            pass

        th = threading.Thread(target=_runner, name=f"vq-flash-{seq}", daemon=True)
        self._worker_thread = th
        th.start()
        return seq

    def _finish_worker_common(self, seq: int, result: Any) -> None:
        self._operation_active = False
        self._worker_thread = None
        if self._pending_op_seq == seq:
            self._pending_result = result
            self._pending_done = True
        if self._on_flashing_active_changed is not None:
            self._on_flashing_active_changed(self._machine.is_active)
        self._sync_controls()

    def _handle_preflight_finished(self, seq: int, report: FlashPreflightReport | None) -> None:
        if self._closed:
            return
        try:
            if report is not None:
                self._render_preflight(report)
                self.preflight_details_btn.setChecked(True)
                verdict = (
                    "PASS"
                    if report.passed
                    else f"BLOCKED ({len(report.blocking_failures)} failure(s))"
                )
                self._current_state = "complete" if report.passed else "error"
                self.state_label.setText(f"State: {self._current_state.upper()}")
                self._append_log(
                    f"Preflight ({report.operation}): {verdict}; token={report.expected_token}"
                )
            else:
                self._current_state = "error"
                self.state_label.setText("State: ERROR")
        finally:
            self._finish_worker_common(seq, report)

    def _handle_op_finished(self, seq: int, outcome: FlashSessionOutcome) -> None:
        if self._closed:
            return
        try:
            self._last_outcome = outcome
            self._current_state = outcome.state
            self.state_label.setText(f"State: {outcome.state.upper()}")
            if outcome.preflight is not None:
                self._render_preflight(outcome.preflight)
            if outcome.operation == "read" and outcome.ok and outcome.rom_bytes is not None:
                self._last_read_bytes = outcome.rom_bytes
                self._last_read_path = outcome.backup_path
            if outcome.operation == "compare" and outcome.compare_report is not None:
                self._log_compare_report(outcome.compare_report)
            if outcome.operation == "write" and outcome.backup_path is not None:
                try:
                    b_bytes = outcome.backup_path.read_bytes()
                except OSError as exc:
                    self._last_backup_path = outcome.backup_path
                    self._last_backup_bytes = None
                    self._last_backup_definition = None
                    self._append_log(
                        f"Warning: backup saved at {outcome.backup_path} but unreadable: {exc}"
                    )
                else:
                    self._last_backup_path = outcome.backup_path
                    self._last_backup_bytes = b_bytes
                    self._last_backup_definition = (
                        self._safe_resolve_definition(b_bytes)
                        if self._rom_definition_resolver is not None
                        else self._rom_definition
                    )
                self._refresh_recovery_backup_display()
            if outcome.operation in ("write", "recovery"):
                # Always clear confirmation checkbox & token after any write/recovery attempt.
                self.confirm_checkbox.setChecked(False)
                self.confirm_token_edit.clear()
            if not outcome.ok and outcome.error:
                self._append_log(f"{outcome.operation.upper()} failed: {outcome.error}")
                if outcome.ecu_corrupted_possible:
                    self._append_log(
                        "CRITICAL: ECU flash erase/write was interrupted or failed. "
                        "Do NOT cycle ignition off; run Recover ECU with a verified stock backup."
                    )
        finally:
            self._finish_worker_common(seq, outcome)

    def wait_for_operation(self, timeout_s: float = 30.0) -> Any:
        """Pump Qt events until the current background flash operation completes."""
        deadline = time.monotonic() + max(0.1, float(timeout_s))
        app = QApplication.instance()
        while not self._pending_done and time.monotonic() < deadline:
            if app is not None:
                app.processEvents()
            time.sleep(0.005)
        if app is not None:
            app.processEvents()
        return self._pending_result

    def _preflight_guard_check(self, operation: FlashOperation) -> tuple[FlashProvider | None, str]:
        self._last_start_error = ""
        if self.is_operation_active:
            msg = "Another flashing operation is already in progress."
            self._last_start_error = msg
            self._append_log(msg)
            return None, msg
        prov = self.selected_provider()
        if prov is None:
            msg = f"{operation.upper()} aborted: no flasher provider selected."
            self._last_start_error = msg
            self._append_log(msg)
            return None, msg
        self._refresh_bus_conflict_banner()
        conflict = self._bus_conflict_reason(prov)
        if conflict:
            msg = f"{operation.upper()} blocked by live bus conflict: {conflict}"
            self._last_start_error = msg
            self._append_log(msg)
            return None, msg
        return prov, ""

    def start_preflight(
        self,
        operation: FlashOperation = "write",
        *,
        image: bytes | None = None,
        rom_definition: RomDefinition | None | Any = _UNSET,
    ) -> bool:
        prov, err = self._preflight_guard_check(operation)
        if prov is None or err:
            return False
        if image is not None:
            payload = bytes(image)
            if rom_definition is _UNSET:
                defn = (
                    self._safe_resolve_definition(payload)
                    if self._rom_definition_resolver is not None
                    else self._rom_definition
                )
            else:
                defn = rom_definition
        elif operation == "recovery":
            if self._last_backup_bytes is None:
                msg = (
                    "PREFLIGHT (recovery) blocked: no verified backup ROM selected "
                    "(will not fall back to target image)."
                )
                self._last_start_error = msg
                self._append_log(msg)
                return False
            payload = self._last_backup_bytes
            defn = self._last_backup_definition if rom_definition is _UNSET else rom_definition
        else:
            payload = self._target_image
            defn = self._rom_definition if rom_definition is _UNSET else rom_definition
        policy = self.current_policy()
        confirmed = self.confirm_checkbox.isChecked()
        token = self.confirm_token_edit.text()
        cs_verifier = self._checksum_verifier
        tid, channel = self._snapshot_transport_selection()

        def _work() -> FlashPreflightReport | None:
            conn = None
            owns = False
            try:
                conn, owns = self._open_connection(prov, transport_id=tid, channel=channel)
                return self._machine.preflight_write(
                    prov,
                    conn,
                    payload,
                    rom_definition=defn,
                    policy=policy,
                    confirmed=confirmed,
                    confirm_token=token,
                    operation=operation,
                    checksum_verifier=cs_verifier,
                )
            except Exception as exc:
                self._on_progress_threadsafe(
                    FlashProgress(state="error", message=f"Preflight connection/probe error: {exc}")
                )
                return None
            finally:
                self._close_connection(conn, owns)

        self._begin_worker(operation=operation, is_preflight=True, target_fn=_work)
        return True

    def run_preflight(
        self,
        operation: FlashOperation = "write",
        *,
        image: bytes | None = None,
        rom_definition: RomDefinition | None | Any = _UNSET,
    ) -> FlashPreflightReport | None:
        if not self.start_preflight(operation, image=image, rom_definition=rom_definition):
            return None
        return self.wait_for_operation()

    def start_read(self, output_path: Path | str | None = None) -> bool:
        prov, err = self._preflight_guard_check("read")
        if prov is None or err:
            return False
        tid, channel = self._snapshot_transport_selection()

        def _work() -> FlashSessionOutcome:
            conn = None
            owns = False
            try:
                conn, owns = self._open_connection(prov, transport_id=tid, channel=channel)
                return self._machine.read_rom(
                    prov,
                    conn,
                    output_path=output_path,
                    on_progress=self._on_progress_threadsafe,
                )
            except Exception as exc:
                return FlashSessionOutcome(
                    ok=False, operation="read", state="error", error=str(exc)
                )
            finally:
                self._close_connection(conn, owns)

        self._begin_worker(operation="read", is_preflight=False, target_fn=_work)
        return True

    def run_read(self, output_path: Path | str | None = None) -> FlashSessionOutcome:
        if not self.start_read(output_path=output_path):
            return FlashSessionOutcome(
                ok=False,
                operation="read",
                state="error",
                error=self._last_start_error or "read could not be started",
            )
        res = self.wait_for_operation()
        return res if isinstance(res, FlashSessionOutcome) else FlashSessionOutcome(
            ok=False, operation="read", state="error", error="read operation timed out"
        )

    def start_verify(self) -> bool:
        prov, err = self._preflight_guard_check("verify")
        if prov is None or err:
            return False
        payload = self._target_image
        tid, channel = self._snapshot_transport_selection()

        def _work() -> FlashSessionOutcome:
            conn = None
            owns = False
            try:
                conn, owns = self._open_connection(prov, transport_id=tid, channel=channel)
                return self._machine.verify_rom(
                    prov,
                    conn,
                    payload,
                    on_progress=self._on_progress_threadsafe,
                )
            except Exception as exc:
                return FlashSessionOutcome(
                    ok=False, operation="verify", state="error", error=str(exc)
                )
            finally:
                self._close_connection(conn, owns)

        self._begin_worker(operation="verify", is_preflight=False, target_fn=_work)
        return True

    def run_verify(self) -> FlashSessionOutcome:
        if not self.start_verify():
            return FlashSessionOutcome(
                ok=False,
                operation="verify",
                state="error",
                error=self._last_start_error or "verify could not be started",
            )
        res = self.wait_for_operation()
        return res if isinstance(res, FlashSessionOutcome) else FlashSessionOutcome(
            ok=False, operation="verify", state="error", error="verify operation timed out"
        )

    def start_compare(self) -> bool:
        prov, err = self._preflight_guard_check("compare")
        if prov is None or err:
            return False
        payload = self._target_image
        tid, channel = self._snapshot_transport_selection()

        def _work() -> FlashSessionOutcome:
            conn = None
            owns = False
            try:
                conn, owns = self._open_connection(prov, transport_id=tid, channel=channel)
                return self._machine.compare_rom(
                    prov,
                    conn,
                    payload,
                    on_progress=self._on_progress_threadsafe,
                )
            except Exception as exc:
                return FlashSessionOutcome(
                    ok=False, operation="compare", state="error", error=str(exc)
                )
            finally:
                self._close_connection(conn, owns)

        self._begin_worker(operation="compare", is_preflight=False, target_fn=_work)
        return True

    def run_compare(self) -> FlashSessionOutcome:
        if not self.start_compare():
            return FlashSessionOutcome(
                ok=False,
                operation="compare",
                state="error",
                error=self._last_start_error or "compare could not be started",
            )
        res = self.wait_for_operation()
        return res if isinstance(res, FlashSessionOutcome) else FlashSessionOutcome(
            ok=False, operation="compare", state="error", error="compare operation timed out"
        )

    def start_write(self) -> bool:
        prov, err = self._preflight_guard_check("write")
        if prov is None or err:
            return False
        mode: FlashWriteMode = (
            "full" if str(self.write_mode_combo.currentData()) == "full" else "block"
        )
        payload = self._target_image
        defn = self._rom_definition
        policy = self.current_policy()
        confirmed = self.confirm_checkbox.isChecked()
        token = self.confirm_token_edit.text()
        cs_verifier = self._checksum_verifier
        tid, channel = self._snapshot_transport_selection()

        def _work() -> FlashSessionOutcome:
            conn = None
            owns = False
            try:
                conn, owns = self._open_connection(prov, transport_id=tid, channel=channel)
                return self._machine.write_rom(
                    prov,
                    conn,
                    payload,
                    rom_definition=defn,
                    policy=policy,
                    confirmed=confirmed,
                    confirm_token=token,
                    mode=mode,
                    checksum_verifier=cs_verifier,
                    on_progress=self._on_progress_threadsafe,
                )
            except Exception as exc:
                return FlashSessionOutcome(
                    ok=False, operation="write", state="error", error=str(exc)
                )
            finally:
                self._close_connection(conn, owns)

        self._begin_worker(operation="write", is_preflight=False, target_fn=_work)
        return True

    def run_write(self) -> FlashSessionOutcome:
        if not self.start_write():
            return FlashSessionOutcome(
                ok=False,
                operation="write",
                state="error",
                error=self._last_start_error or "write could not be started",
            )
        res = self.wait_for_operation()
        return res if isinstance(res, FlashSessionOutcome) else FlashSessionOutcome(
            ok=False, operation="write", state="error", error="write operation timed out"
        )

    def start_recovery(
        self,
        backup_image: bytes | None = None,
        *,
        rom_definition: RomDefinition | None | Any = _UNSET,
    ) -> bool:
        prov, err = self._preflight_guard_check("recovery")
        if prov is None or err:
            return False
        if backup_image is not None:
            payload = bytes(backup_image)
            if rom_definition is not _UNSET:
                defn = rom_definition
            elif self._rom_definition_resolver is not None:
                defn = self._safe_resolve_definition(payload)
            else:
                defn = self._last_backup_definition or self._rom_definition
        elif self._last_backup_bytes is not None:
            payload = self._last_backup_bytes
            defn = (
                self._last_backup_definition
                if rom_definition is _UNSET
                else rom_definition
            )
        else:
            msg = (
                "RECOVERY blocked: no verified backup ROM selected "
                "(will not fall back to target image)."
            )
            self._last_start_error = msg
            self._append_log(msg)
            return False

        policy = self.current_policy()
        confirmed = self.confirm_checkbox.isChecked()
        token = self.confirm_token_edit.text()
        cs_verifier = self._checksum_verifier
        tid, channel = self._snapshot_transport_selection()

        def _work() -> FlashSessionOutcome:
            conn = None
            owns = False
            try:
                conn, owns = self._open_connection(prov, transport_id=tid, channel=channel)
                return self._machine.recover_ecu(
                    prov,
                    conn,
                    payload,
                    rom_definition=defn,
                    policy=policy,
                    confirmed=confirmed,
                    confirm_token=token,
                    checksum_verifier=cs_verifier,
                    on_progress=self._on_progress_threadsafe,
                )
            except Exception as exc:
                return FlashSessionOutcome(
                    ok=False, operation="recovery", state="error", error=str(exc)
                )
            finally:
                self._close_connection(conn, owns)

        self._begin_worker(operation="recovery", is_preflight=False, target_fn=_work)
        return True

    def run_recovery(
        self,
        backup_image: bytes | None = None,
        *,
        rom_definition: RomDefinition | None | Any = _UNSET,
    ) -> FlashSessionOutcome:
        if not self.start_recovery(backup_image=backup_image, rom_definition=rom_definition):
            return FlashSessionOutcome(
                ok=False,
                operation="recovery",
                state="error",
                error=self._last_start_error or "no verified backup ROM selected for recovery",
            )
        res = self.wait_for_operation()
        return res if isinstance(res, FlashSessionOutcome) else FlashSessionOutcome(
            ok=False, operation="recovery", state="error", error="recovery operation timed out"
        )

    def request_abort(self) -> None:
        if self._machine.is_point_of_no_return or is_point_of_no_return_state(
            self._current_state
        ):
            self._append_log(
                "Abort ignored: active flash erase/write has passed point of no return."
            )
            return
        self._machine.abort()
        self._append_log("Abort requested by operator...")

    def _handle_identify_finished(
        self, seq: int, ident: FlashEcuIdentity | None, err: str
    ) -> None:
        if self._closed:
            return
        try:
            if err:
                self._current_state = "error"
                self.state_label.setText("State: ERROR")
                self._append_log(f"Identify ECU failed: {err}")
            elif ident is not None:
                self._refresh_ecu_status_badges(ident, ident.battery_voltage)
                self._run_local_image_audit()
                self._current_state = "complete"
                self.state_label.setText("State: COMPLETE")
                v_str = (
                    f", VBAT={ident.battery_voltage:.2f} V"
                    if ident.battery_voltage is not None
                    else ""
                )
                size_str = f", size=0x{ident.rom_size:X}" if ident.rom_size > 0 else ""
                boot_str = " [LOW-ROM BOOTLOADER]" if ident.in_bootloader else ""
                extras = ", ".join(f"{k}={v}" for k, v in (ident.extra or {}).items())
                ext_str = f" ({extras})" if extras else ""
                self._append_log(
                    f"ECU identified: {ident.display_id} ({ident.mcu or '?'}{size_str}{v_str}){boot_str}{ext_str}"
                )
            else:
                self._current_state = "idle"
                self.state_label.setText("State: IDLE")
        finally:
            self._finish_worker_common(seq, ident)

    def _handle_eeprom_finished(
        self, seq: int, data: bytes | None, out_path_str: str, err: str
    ) -> None:
        if self._closed:
            return
        try:
            if err or data is None:
                self._current_state = "error"
                self.state_label.setText("State: ERROR")
                self._append_log(f"Read EEPROM failed: {err or 'no data returned'}")
            else:
                self.progress_bar.setValue(100)
                self._current_state = "complete"
                self.state_label.setText("State: COMPLETE")
                sha = hashlib.sha256(data).hexdigest()
                self._append_log(
                    f"EEPROM read complete: {len(data)} bytes saved to {out_path_str} (sha256={sha[:16]})"
                )
        finally:
            self._finish_worker_common(seq, data)

    def start_identify(self) -> bool:
        prov, err = self._preflight_guard_check("read")
        if prov is None or err:
            return False
        tid, channel = self._snapshot_transport_selection()
        self._op_seq += 1
        seq = self._op_seq
        self._operation_active = True
        self._pending_op_seq = seq
        self._pending_result = None
        self._pending_done = False
        self._op_started_at = time.monotonic()
        self._current_state = "preflight"
        self.state_label.setText("State: IDENTIFY")
        self.progress_bar.setFormat("%p%")
        self.progress_bar.setValue(0)
        if self._on_flashing_active_changed is not None:
            self._on_flashing_active_changed(True)
        self._sync_controls()
        with self._signal_lock:
            self._worker_running = True

        def _runner() -> None:
            conn = None
            owns = False
            ident: FlashEcuIdentity | None = None
            err_msg = ""
            try:
                conn, owns = self._open_connection(prov, transport_id=tid, channel=channel)
                ident = prov.identify_ecu(conn)
            except Exception as exc:
                err_msg = str(exc)
            finally:
                self._close_connection(conn, owns)
                self._emit_safe(self._signals.identify_finished, seq, ident, err_msg)
                with self._signal_lock:
                    self._worker_running = False
                    if self._defer_signal_delete:
                        try:
                            self._signals.worker_exited.emit()
                        except RuntimeError:
                            pass

        th = threading.Thread(target=_runner, name=f"vq-flash-id-{seq}", daemon=True)
        self._worker_thread = th
        th.start()
        return True

    def start_read_eeprom(self, output_path: Path | str) -> bool:
        prov, err = self._preflight_guard_check("read")
        if prov is None or err:
            return False
        read_eeprom_fn = getattr(prov, "read_eeprom", None)
        if not callable(read_eeprom_fn):
            self._append_log(f"Provider {prov.provider_id!r} does not support Serial EEPROM read.")
            return False
        out_path = Path(output_path)
        tid, channel = self._snapshot_transport_selection()
        self._op_seq += 1
        seq = self._op_seq
        self._operation_active = True
        self._pending_op_seq = seq
        self._pending_result = None
        self._pending_done = False
        self._op_started_at = time.monotonic()
        self._current_state = "backup"
        self.state_label.setText("State: EEPROM")
        self.progress_bar.setFormat("%p%")
        self.progress_bar.setValue(0)
        if self._on_flashing_active_changed is not None:
            self._on_flashing_active_changed(True)
        self._sync_controls()
        with self._signal_lock:
            self._worker_running = True

        def _runner() -> None:
            conn = None
            owns = False
            data: bytes | None = None
            err_msg = ""
            try:
                conn, owns = self._open_connection(prov, transport_id=tid, channel=channel)
                data = bytes(
                    read_eeprom_fn(
                        conn,
                        on_progress=lambda d, t: self._on_progress_threadsafe(
                            FlashProgress(state="backup", bytes_done=d, bytes_total=t)
                        ),
                    )
                )
                out_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = out_path.with_name(f".{out_path.name}.tmp")
                tmp.write_bytes(data)
                tmp.replace(out_path)
            except Exception as exc:
                err_msg = str(exc)
                data = None
            finally:
                self._close_connection(conn, owns)
                self._emit_safe(self._signals.eeprom_finished, seq, data, str(out_path), err_msg)
                with self._signal_lock:
                    self._worker_running = False
                    if self._defer_signal_delete:
                        try:
                            self._signals.worker_exited.emit()
                        except RuntimeError:
                            pass

        th = threading.Thread(target=_runner, name=f"vq-flash-eep-{seq}", daemon=True)
        self._worker_thread = th
        th.start()
        return True

    def _on_identify_clicked(self) -> None:
        self.start_identify()

    def _on_read_eeprom_clicked(self) -> None:
        if self.selected_provider() is None:
            self._append_log("EEPROM read aborted: no flasher provider selected.")
            return
        start_dir = self._get_dir("rom") if self._get_dir is not None else ""
        default_name = (
            f"{self._last_identity.display_id}_eeprom.bin"
            if self._last_identity is not None and self._last_identity.display_id
            else "ecu_eeprom.bin"
        )
        initial = str(Path(start_dir) / default_name) if start_dir else default_name
        chosen, _ = QFileDialog.getSaveFileName(
            self,
            "Save 4 KiB Serial EEPROM Dump",
            initial,
            "EEPROM Images (*.bin);;All files (*)",
        )
        if not chosen:
            self._append_log("EEPROM read cancelled (no output file selected).")
            return
        out_path = Path(chosen)
        if self._remember_dir is not None:
            self._remember_dir("rom", out_path)
        self.start_read_eeprom(out_path)

    def _on_preflight_clicked(self) -> None:
        op: FlashOperation = (
            "recovery" if str(self.preflight_op_combo.currentData()) == "recovery" else "write"
        )
        if op == "recovery" and self._last_backup_bytes is None:
            if not self._prompt_select_recovery_backup():
                return
        if self.settings_dialog.isVisible():
            self.settings_dialog.accept()
        self.start_preflight(op)

    def _on_verify_clicked(self) -> None:
        self.start_verify()

    def _on_compare_clicked(self) -> None:
        self.start_compare()

    def _on_write_clicked(self) -> None:
        self.start_write()

    def _on_open_readback_clicked(self) -> None:
        if self._on_rom_read is not None and self._last_read_bytes is not None:
            try:
                self._on_rom_read(self._last_read_bytes, self._last_read_path)
            except Exception as exc:
                self._append_log(f"Failed to open readback in editor: {exc}")
            else:
                label = (
                    self._last_read_path.name
                    if self._last_read_path is not None
                    else "readback buffer"
                )
                self._append_log(f"Opened readback in ROM Editor: {label}")

    def _on_browse_image(self) -> None:
        start_dir = self._get_dir("rom") if self._get_dir is not None else ""
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "Select Target ROM Image",
            start_dir,
            "ROM Images (*.bin);;All files (*)",
        )
        if not chosen:
            return
        if self._remember_dir is not None:
            self._remember_dir("rom", chosen)
        path = Path(chosen)
        try:
            data = safe_read_file_bytes(path, max_bytes=MAX_ROM_IMAGE_BYTES)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "ROM Read Error", f"Failed to read {path}:\n{exc}")
            return
        self.set_target_image(data, rom_definition=None, label=str(path))

    def _on_browse_backup_dir(self) -> None:
        start_dir = self.backup_dir_edit.text().strip() or (
            self._get_dir("rom") if self._get_dir is not None else ""
        )
        chosen = QFileDialog.getExistingDirectory(self, "Select Backup Directory", start_dir)
        if chosen:
            self.backup_dir_edit.setText(chosen)

    def _on_read_clicked(self) -> None:
        if self.selected_provider() is None:
            self._append_log("Read aborted: no flasher provider selected.")
            return
        start_dir = self._get_dir("rom") if self._get_dir is not None else ""
        chosen, _ = QFileDialog.getSaveFileName(
            self,
            "Save ECU ROM Readback",
            start_dir,
            "ROM Images (*.bin);;All files (*)",
        )
        if not chosen:
            self._append_log("ROM read cancelled (no output file selected).")
            return
        out_path = Path(chosen)
        if self._remember_dir is not None:
            self._remember_dir("rom", out_path)
        self.start_read(output_path=out_path)

    def _on_browse_recovery_backup(self) -> None:
        self._prompt_select_recovery_backup()

    def _prompt_select_recovery_backup(self) -> bool:
        start_dir = self.backup_dir_edit.text().strip() or (
            self._get_dir("rom") if self._get_dir is not None else ""
        )
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "Select Verified Backup ROM for Recovery",
            start_dir,
            "ROM Images (*.bin);;All files (*)",
        )
        if not chosen:
            return False
        path = Path(chosen)
        try:
            data = safe_read_file_bytes(path, max_bytes=MAX_ROM_IMAGE_BYTES)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Backup Read Error", f"Failed to read backup:\n{exc}")
            return False
        defn = self._safe_resolve_definition(data)
        self._last_backup_path = path
        self._last_backup_bytes = data
        self._last_backup_definition = defn
        self._refresh_recovery_backup_display()
        self._invalidate_confirmation_and_preflight(clear_token=True)
        self._append_log(
            f"Recovery backup loaded: {path.name} ({len(data)} bytes, "
            f"sha256={hashlib.sha256(data).hexdigest()[:8].upper()})"
        )
        return True

    def _on_recover_clicked(self) -> None:
        if self._last_backup_bytes is None:
            if not self._prompt_select_recovery_backup():
                return
        self.start_recovery()

    def cleanup_signals(self) -> None:
        """Idempotently disconnect and safely schedule deletion of the unparented worker signal bridge."""
        try:
            if self.settings_dialog.isVisible():
                self.settings_dialog.close()
        except RuntimeError:
            pass
        with self._signal_lock:
            self._closed = True
            if self._signals_cleaned:
                return
            self._signals_cleaned = True
            worker_alive = self._worker_running
            for sig in (
                self._signals.state_changed,
                self._signals.progress,
                self._signals.preflight_finished,
                self._signals.op_finished,
                self._signals.identify_finished,
                self._signals.eeprom_finished,
            ):
                try:
                    sig.disconnect()
                except (RuntimeError, TypeError):
                    pass
            if worker_alive:
                # Defer QObject deletion and window unlock until the background thread exits so
                # _runner() cannot emit into a deleted C++ QObject and _flashing_active never wedges.
                self._defer_signal_delete = True
                signals_obj = self._signals
                on_active = self._on_flashing_active_changed
                signal_lock = self._signal_lock

                def _on_deferred_worker_exit() -> None:
                    with signal_lock:
                        try:
                            signals_obj.worker_exited.disconnect()
                        except (RuntimeError, TypeError):
                            pass
                        try:
                            signals_obj.deleteLater()
                        except RuntimeError:
                            pass
                    if on_active is not None:
                        try:
                            on_active(False)
                        except Exception:
                            pass

                self._signals.worker_exited.connect(
                    _on_deferred_worker_exit, Qt.ConnectionType.QueuedConnection
                )
            else:
                try:
                    self._signals.deleteLater()
                except RuntimeError:
                    pass

    def _guard_close(self) -> bool:
        if self.is_operation_active:
            self._append_log("Cannot close Flasher dialog while an operation is active.")
            return False
        return True

    def accept(self) -> None:
        if not self._guard_close():
            return
        self.cleanup_signals()
        super().accept()

    def reject(self) -> None:
        if not self._guard_close():
            return
        self.cleanup_signals()
        super().reject()

    def done(self, result: int) -> None:
        if not self._guard_close():
            return
        self.cleanup_signals()
        super().done(result)

    def closeEvent(self, event) -> None:  # type: ignore[override]
        if not self._guard_close():
            event.ignore()
            return
        self.cleanup_signals()
        super().closeEvent(event)


__all__ = ["FlashDialog"]
