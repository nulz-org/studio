"""Compact ECU Flasher dialog integrating ``FlashStateMachine`` and ``FlashProvider`` plugins."""

from __future__ import annotations

import datetime as _dt
import hashlib
import inspect
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Mapping

from PySide6.QtCore import QObject, Qt, Signal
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
    QGroupBox,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from nulz import logfile as dashboard_log
from nulz.flashing import (
    FlashAbortedError,
    FlashCompareReport,
    FlashEcuIdentity,
    FlashOperation,
    FlashPolicy,
    FlashProgress,
    FlashSessionOutcome,
    FlashState,
    FlashStateMachine,
    FlashWriteMode,
    compare_rom_images,
    crc16_ccitt_reflected,
    expected_confirmation_token,
    is_point_of_no_return_state,
    provider_capabilities,
    save_atomic_backup,
)
from nulz.flashing.engine import (
    _definition_without_stock_prefix,
    _format_size,
    _format_supersession_detail,
    _ids_compatible,
)
from nulz.plugins.api import FlashProvider, FlashRegistry, FlashResult, TransportRegistry
from nulz.qt_ui.theme import MONO_CSS, configure_form_layout
from nulz.rom.checksums import (
    ChecksumRegistry,
    ChecksumReport,
    recalculate_checksums as recalc_rom_checksums,
    recalculate_rom_definition_checksums,
    resolve_checksum_provider,
    verify_checksums as verify_rom_checksums,
    verify_rom_definition_checksums,
)
from nulz.rom.defs import RomDefinition, RomSupersession, find_supersession
from nulz.rom.engine import MAX_ROM_IMAGE_BYTES, RomSession, safe_read_file_bytes
from nulz.transport.base import TransportConfig

_UNSET: Any = object()
_VBAT_WARN_THRESHOLD_V = 11.8
_VBAT_HARD_FLOOR_V = 10.5


class _FlashWorkerSignals(QObject):
    """Unparented signal bridge carrying background worker updates safely to the Qt GUI thread."""

    state_changed = Signal(str, bool)
    progress = Signal(object)
    op_finished = Signal(int, object)
    identify_finished = Signal(int, object, str)
    eeprom_finished = Signal(int, object, str, str)
    eeprom_write_finished = Signal(int, object, str)
    reboot_finished = Signal(int, object, str)
    worker_exited = Signal()


class FlashConfirmDialog(QDialog):
    """Explicit confirmation dialog shown before every Write ROM or Recover ECU operation."""

    def __init__(
        self,
        *,
        operation: FlashOperation,
        ecu_summary: str,
        rom_label: str,
        rom_size: int,
        rom_sha8: str,
        vbat: float | None,
        checksum_text: str,
        checksum_valid: bool,
        can_recalculate_checksums: bool,
        on_recalculate_checksums: Callable[[], tuple[bool, str, str]] | None,
        write_mode_options: list[tuple[str, str]] | None,
        write_mode_note: str,
        warnings: list[str],
        blockers: list[str],
        supersession_detail: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._operation = operation
        self._on_recalculate = on_recalculate_checksums
        self._non_checksum_blockers = [
            b for b in blockers if "checksum" not in b.lower()
        ]
        self._checksum_valid = bool(checksum_valid)

        is_recovery = operation == "recovery"
        self.setWindowTitle("Confirm ECU Recovery" if is_recovery else "Confirm Write ROM")
        self.setModal(True)
        self.setMinimumWidth(620)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        form = QFormLayout()
        configure_form_layout(form)
        form.setVerticalSpacing(8)

        self.ecu_label = QLabel(ecu_summary, self)
        self.ecu_label.setStyleSheet(f"font-family: {MONO_CSS}; font-weight: 600;")
        form.addRow("Target ECU:", self.ecu_label)

        self.rom_label = QLabel(
            f"{rom_label} ({_format_size(rom_size)}, SHA-256: {rom_sha8})", self
        )
        self.rom_label.setWordWrap(True)
        form.addRow("ROM File:", self.rom_label)

        cs_row = QHBoxLayout()
        cs_row.setSpacing(8)
        clean_cs_text = checksum_text.removeprefix("Checksums:").strip() or checksum_text
        self.checksum_label = QLabel(clean_cs_text, self)
        self.checksum_label.setWordWrap(True)
        self.checksum_label.setStyleSheet(
            f"font-family: {MONO_CSS};"
            + ("" if self._checksum_valid else " color: #F87171; font-weight: 600;")
        )
        self.recalc_btn = QPushButton("Recalculate Checksums", self)
        self.recalc_btn.setAutoDefault(False)
        self.recalc_btn.setDefault(False)
        self.recalc_btn.setVisible((not self._checksum_valid) and can_recalculate_checksums)
        self.recalc_btn.clicked.connect(self._on_recalc_clicked)
        cs_row.addWidget(self.checksum_label, 1)
        cs_row.addWidget(self.recalc_btn)
        form.addRow("Checksums:", cs_row)

        if vbat is not None:
            self.vbat_label = QLabel(f"{vbat:.2f} V", self)
            self.vbat_label.setStyleSheet(f"font-family: {MONO_CSS};")
            form.addRow("Battery:", self.vbat_label)

        self.supersession_label: QLabel | None = None
        if supersession_detail:
            self.supersession_label = QLabel(supersession_detail, self)
            self.supersession_label.setWordWrap(True)
            self.supersession_label.setStyleSheet(f"font-family: {MONO_CSS};")
            form.addRow("Supersession:", self.supersession_label)

        self.mode_combo: QComboBox | None = None
        if write_mode_options:
            mode_box = QVBoxLayout()
            mode_box.setSpacing(4)
            self.mode_combo = QComboBox(self)
            for title, data in write_mode_options:
                self.mode_combo.addItem(title, data)
            mode_box.addWidget(self.mode_combo)
            if write_mode_note:
                note_lbl = QLabel(write_mode_note, self)
                note_lbl.setProperty("role", "muted")
                note_lbl.setWordWrap(True)
                mode_box.addWidget(note_lbl)
            form.addRow("Write Mode:", mode_box)

        root.addLayout(form)

        # Warnings box (non-blocking)
        self.warnings_label = QLabel("", self)
        self.warnings_label.setWordWrap(True)
        self.warnings_label.setStyleSheet("color: #FBBF24;")
        if warnings:
            self.warnings_label.setText("\n".join(f"Warning: {w}" for w in warnings))
            root.addWidget(self.warnings_label)
        else:
            self.warnings_label.setVisible(False)

        # Hard blockers box (prevents write)
        self.blockers_label = QLabel("", self)
        self.blockers_label.setWordWrap(True)
        self.blockers_label.setStyleSheet("color: #F87171; font-weight: 600;")
        root.addWidget(self.blockers_label)

        note = QLabel(
            "Do not disconnect the adapter or turn off ignition while flashing is in progress.",
            self,
        )
        note.setProperty("role", "muted")
        note.setWordWrap(True)
        root.addWidget(note)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.cancel_btn = QPushButton("Cancel", self)
        self.confirm_btn = QPushButton("Recover ECU" if is_recovery else "Write ROM", self)
        for btn in (self.cancel_btn, self.confirm_btn):
            btn.setAutoDefault(False)
            btn.setDefault(False)
            btn.setMinimumWidth(104)
        self.cancel_btn.clicked.connect(self.reject)
        self.confirm_btn.clicked.connect(self.accept)
        btn_row.addWidget(self.cancel_btn)
        btn_row.addWidget(self.confirm_btn)
        root.addLayout(btn_row)

        self._refresh_blocker_state(blockers)
        self.adjustSize()

    def selected_write_choice(self) -> str:
        if self.mode_combo is None:
            return "full"
        return str(self.mode_combo.currentData() or "full")

    def _refresh_blocker_state(self, blockers: list[str]) -> None:
        if blockers:
            self.blockers_label.setText("\n".join(f"Blocked: {b}" for b in blockers))
            self.blockers_label.setVisible(True)
            self.confirm_btn.setEnabled(False)
        else:
            self.blockers_label.clear()
            self.blockers_label.setVisible(False)
            self.confirm_btn.setEnabled(True)

    def _on_recalc_clicked(self) -> None:
        if self._on_recalculate is None:
            return
        ok, new_cs_text, new_sha8 = self._on_recalculate()
        self._checksum_valid = bool(ok)
        self.checksum_label.setText(new_cs_text.removeprefix("Checksums:").strip() or new_cs_text)
        self.checksum_label.setStyleSheet(
            f"font-family: {MONO_CSS};"
            + ("" if self._checksum_valid else " color: #F87171; font-weight: 600;")
        )
        if new_sha8:
            cur = self.rom_label.text()
            if "SHA-256:" in cur:
                head = cur.split("SHA-256:")[0]
                self.rom_label.setText(f"{head}SHA-256: {new_sha8})")
        if self._checksum_valid:
            self.recalc_btn.setVisible(False)
            self._refresh_blocker_state(self._non_checksum_blockers)


class EepromWriteConfirmDialog(QDialog):
    """Explicit confirmation dialog shown before every Write EEPROM operation."""

    def __init__(
        self,
        *,
        ecu_summary: str,
        image_label: str,
        image_size: int,
        image_sha8: str,
        image_crc16: int,
        default_backup_path: Path,
        vbat: float | None,
        warnings: list[str],
        expected_eeprom_size: int = 0,
        eeprom_description: str = "",
        supports_reboot: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._image_size = int(image_size)
        self._expected_eeprom_size = max(0, int(expected_eeprom_size))
        self.setWindowTitle("Confirm Write EEPROM")
        self.setModal(True)
        self.setMinimumWidth(620)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        form = QFormLayout()
        configure_form_layout(form)
        form.setVerticalSpacing(8)

        self.ecu_label = QLabel(ecu_summary, self)
        self.ecu_label.setStyleSheet(f"font-family: {MONO_CSS}; font-weight: 600;")
        form.addRow("Target ECU:", self.ecu_label)

        self.image_label = QLabel(
            f"{image_label} ({_format_size(self._image_size)}, SHA-256: {image_sha8}, CRC-16: 0x{image_crc16:04X})",
            self,
        )
        self.image_label.setWordWrap(True)
        form.addRow("EEPROM File:", self.image_label)

        bkp_row = QHBoxLayout()
        bkp_row.setSpacing(8)
        self.backup_path_edit = QLineEdit(str(default_backup_path), self)
        self.backup_path_edit.setPlaceholderText("Path for mandatory pre-write EEPROM backup")
        self.backup_browse_btn = QPushButton("Browse...", self)
        self.backup_browse_btn.setAutoDefault(False)
        self.backup_browse_btn.setDefault(False)
        self.backup_browse_btn.clicked.connect(self._on_browse_backup)
        self.backup_path_edit.textChanged.connect(self._refresh_blockers)
        bkp_row.addWidget(self.backup_path_edit, 1)
        bkp_row.addWidget(self.backup_browse_btn)
        form.addRow("Pre-write Backup:", bkp_row)

        self.mode_combo = QComboBox(self)
        self.mode_combo.addItem("Changed pages only (fast, recommended)", True)
        self.mode_combo.addItem("Write all pages (force)", False)
        form.addRow("Write Mode:", self.mode_combo)

        self.auto_reboot_checkbox = QCheckBox(
            "Auto-reboot ECU after write", self
        )
        self.auto_reboot_checkbox.setChecked(False)
        self.auto_reboot_checkbox.setToolTip(
            "When unchecked, the programming session stays active so you can run another "
            "EEPROM read/write immediately, then reboot the ECU when finished. "
            "On error, the ECU is never auto-rebooted."
        )
        if supports_reboot:
            form.addRow("Post-write:", self.auto_reboot_checkbox)
        else:
            self.auto_reboot_checkbox.setVisible(False)

        if vbat is not None:
            self.vbat_label = QLabel(f"{vbat:.2f} V", self)
            self.vbat_label.setStyleSheet(f"font-family: {MONO_CSS};")
            form.addRow("Battery:", self.vbat_label)

        root.addLayout(form)

        self.warnings_label = QLabel("", self)
        self.warnings_label.setWordWrap(True)
        self.warnings_label.setStyleSheet("color: #FBBF24;")
        if warnings:
            self.warnings_label.setText("\n".join(f"Warning: {w}" for w in warnings))
            root.addWidget(self.warnings_label)
        else:
            self.warnings_label.setVisible(False)

        self.blockers_label = QLabel("", self)
        self.blockers_label.setWordWrap(True)
        self.blockers_label.setStyleSheet("color: #F87171; font-weight: 600;")
        root.addWidget(self.blockers_label)

        eep_desc = (eeprom_description or "").strip() or "ECU Serial EEPROM"
        note = QLabel(
            f"Writes {eep_desc} only; internal flash is untouched. "
            "Current EEPROM is backed up automatically before writing. "
            "If auto-reboot is off, use Reboot ECU or cycle ignition when finished.",
            self,
        )
        note.setProperty("role", "muted")
        note.setWordWrap(True)
        root.addWidget(note)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        self.cancel_btn = QPushButton("Cancel", self)
        self.confirm_btn = QPushButton("Write EEPROM", self)
        for btn in (self.cancel_btn, self.confirm_btn):
            btn.setAutoDefault(False)
            btn.setDefault(False)
            btn.setMinimumWidth(116)
        self.cancel_btn.clicked.connect(self.reject)
        self.confirm_btn.clicked.connect(self.accept)
        btn_row.addWidget(self.cancel_btn)
        btn_row.addWidget(self.confirm_btn)
        root.addLayout(btn_row)

        self._refresh_blockers()
        self.adjustSize()

    def selected_backup_path(self) -> Path | None:
        raw = self.backup_path_edit.text().strip()
        return Path(raw) if raw else None

    def selected_only_changed_pages(self) -> bool:
        return bool(self.mode_combo.currentData())

    def selected_auto_reboot(self) -> bool:
        return bool(self.auto_reboot_checkbox.isChecked())

    def _on_browse_backup(self) -> None:
        initial = self.backup_path_edit.text().strip() or "ecu_eeprom_backup.bin"
        chosen, _ = QFileDialog.getSaveFileName(
            self,
            "Save Pre-Write EEPROM Backup",
            initial,
            "EEPROM Images (*.bin);;All files (*)",
        )
        if chosen:
            self.backup_path_edit.setText(chosen)

    def _refresh_blockers(self) -> None:
        blockers: list[str] = []
        if self._image_size <= 0:
            blockers.append("EEPROM image is empty.")
        elif self._expected_eeprom_size > 0 and self._image_size != self._expected_eeprom_size:
            blockers.append(
                f"EEPROM image must be exactly {self._expected_eeprom_size} bytes "
                f"({_format_size(self._expected_eeprom_size)}), got {self._image_size} bytes."
            )
        bkp = self.selected_backup_path()
        if bkp is None:
            blockers.append("Pre-write backup file path is required.")
        elif bkp.exists() or bkp.is_symlink():
            blockers.append(f"Backup path already exists (choose a new file): {bkp}")
        if blockers:
            self.blockers_label.setText("\n".join(f"Blocked: {b}" for b in blockers))
            self.blockers_label.setVisible(True)
            self.confirm_btn.setEnabled(False)
        else:
            self.blockers_label.clear()
            self.blockers_label.setVisible(False)
            self.confirm_btn.setEnabled(True)


class FlashDialog(QDialog):
    """Compact PCMflash-style Read / Verify / Compare / Write / Recovery dialog."""

    def __init__(
        self,
        flash_registry: FlashRegistry,
        *,
        checksum_registry: ChecksumRegistry | None = None,
        transport_registry: TransportRegistry | None = None,
        connection_factory: Callable[[FlashProvider], Any] | None = None,
        default_transport_provider: str = "",
        default_channel: str = "",
        default_channel_label: str = "",
        default_interface: str = "",
        default_bitrate: int = 500_000,
        default_reset_channel: bool = False,
        active_rom_bytes: bytes | None = None,
        active_rom_original_bytes: bytes | None = None,
        active_rom_definition: RomDefinition | None = None,
        active_rom_session: RomSession | None = None,
        active_rom_label: str = "",
        active_rom_dirty: bool = False,
        active_rom_mirror_mismatches: int = 0,
        on_active_rom_changed: Callable[[], None] | None = None,
        rom_definition_resolver: Callable[[bytes], RomDefinition | None] | None = None,
        supersessions: Mapping[str, RomSupersession] | None = None,
        live_bus_conflict_provider: Callable[[], str] | None = None,
        on_disconnect_live_bus: Callable[[], None] | None = None,
        on_flashing_active_changed: Callable[[bool], None] | None = None,
        on_rom_read: Callable[[bytes, Path | None], None] | None = None,
        get_dir: Callable[[str], str] | None = None,
        remember_dir: Callable[[str, str | Path], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._registry = flash_registry
        self._checksum_registry = checksum_registry
        self._transport_registry = transport_registry
        self._connection_factory = connection_factory
        self._default_transport_provider = default_transport_provider.strip()
        self._default_channel = default_channel.strip()
        self._default_interface = default_interface.strip()
        self._default_bitrate = int(default_bitrate) if default_bitrate else 500_000
        self._default_reset_channel = bool(default_reset_channel)
        self._channel_labels: dict[str, str] = {}
        if self._default_channel and default_channel_label.strip():
            self._channel_labels[self._default_channel] = default_channel_label.strip()
        self._rom_definition_resolver = rom_definition_resolver
        self._supersessions: dict[str, RomSupersession] = (
            dict(supersessions) if supersessions else {}
        )
        self._detected_supersession: RomSupersession | None = None
        self._active_supersession: RomSupersession | None = None
        self._supersession_detail: str = ""
        self._last_rom_id_mismatch: bool = False
        self._active_rom_session: RomSession | None = active_rom_session
        self._on_active_rom_changed = on_active_rom_changed
        self._live_bus_conflict_provider = live_bus_conflict_provider
        self._on_disconnect_live_bus = on_disconnect_live_bus
        self._on_flashing_active_changed = on_flashing_active_changed
        self._on_rom_read = on_rom_read
        self._get_dir = get_dir
        self._remember_dir = remember_dir

        if active_rom_bytes is None and active_rom_session is not None:
            active_rom_bytes = bytes(active_rom_session.working)
        if active_rom_original_bytes is None and active_rom_session is not None:
            active_rom_original_bytes = bytes(active_rom_session.stock_bytes)
        if active_rom_definition is None and active_rom_session is not None:
            active_rom_definition = active_rom_session.definition
        self._target_image: bytes = bytes(active_rom_bytes) if active_rom_bytes else b""
        self._reference_image: bytes | None = (
            bytes(active_rom_original_bytes) if active_rom_original_bytes else None
        )
        self._rom_definition: RomDefinition | None = active_rom_definition
        self._target_label: str = active_rom_label
        self._target_dirty: bool = bool(active_rom_dirty)
        self._target_mirror_mismatches: int = int(active_rom_mirror_mismatches)
        if self._target_image and self._rom_definition is None and self._rom_definition_resolver is not None:
            try:
                self._rom_definition = self._rom_definition_resolver(self._target_image)
            except Exception:
                self._rom_definition = None

        self._last_read_bytes: bytes | None = None
        self._last_read_path: Path | None = None
        self._ecu_baseline_bytes: bytes | None = None
        self._active_write_image: bytes | None = None
        self._last_identity: FlashEcuIdentity | None = None
        self._last_voltage: float | None = None
        self._last_outcome: FlashSessionOutcome | None = None
        self._checksum_verifier: Callable[[bytes], Any] | None = None
        self._last_checksum_valid: bool = True
        self._last_checksum_text: str = "Checksums: --"
        self._last_size_ok: bool = True
        self._last_size_blocker: str = ""
        self._last_rom_id_warning: str = ""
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
        self._cancel_event: threading.Event | None = None
        self._pending_op_seq: int | None = None
        self._pending_result: Any = None
        self._pending_done = False
        self._last_start_error = ""
        self._channel_by_transport: dict[str, str] = {}
        if self._default_transport_provider and self._default_channel:
            self._channel_by_transport[self._default_transport_provider] = self._default_channel
        self._active_transport_id: str = self._default_transport_provider
        self._j2534_autofill_attempted: bool = False

        self._signals = _FlashWorkerSignals()
        self._signals.state_changed.connect(
            self._handle_state_changed, Qt.ConnectionType.QueuedConnection
        )
        self._signals.progress.connect(
            self._handle_progress, Qt.ConnectionType.QueuedConnection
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
        self._signals.eeprom_write_finished.connect(
            self._handle_eeprom_write_finished, Qt.ConnectionType.QueuedConnection
        )
        self._signals.reboot_finished.connect(
            self._handle_reboot_finished, Qt.ConnectionType.QueuedConnection
        )

        self._machine = FlashStateMachine(
            checksum_registry=checksum_registry,
            on_state_change=self._on_machine_state_change_threadsafe,
        )

        self.setWindowTitle("ECU Flasher")
        self.resize(840, 560)
        self.setMinimumSize(760, 500)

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
            "Disconnect Live Telemetry && Stop Recording", self._bus_banner
        )
        self.disconnect_bus_btn.clicked.connect(self._on_disconnect_bus_clicked)
        bus_row.addWidget(self.bus_conflict_label, 1)
        bus_row.addWidget(self.disconnect_bus_btn)
        self._bus_banner.setVisible(False)
        root.addWidget(self._bus_banner)

        # 1. Compact ECU & adapter header bar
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
        self.ecu_boot_badge = QLabel("Bootloader", self.ecu_status_frame)
        self.ecu_boot_badge.setStyleSheet(
            f"font-family: {MONO_CSS}; font-weight: 600; color: #F87171;"
        )
        self.ecu_boot_badge.setVisible(False)
        self.ecu_vbat_badge = QLabel("VBAT: --", self.ecu_status_frame)
        self.ecu_vbat_badge.setStyleSheet(f"font-family: {MONO_CSS};")

        self.settings_btn = QPushButton("Settings...", self.ecu_status_frame)
        self.settings_btn.setMinimumWidth(96)
        self.settings_btn.setToolTip("Configure flasher backend, transport, and channel.")
        self.settings_btn.clicked.connect(self.open_settings_dialog)

        ecu_row.addWidget(self.ecu_id_badge)
        ecu_row.addWidget(self.ecu_boot_badge)
        ecu_row.addWidget(self.ecu_vbat_badge)
        ecu_row.addStretch(1)
        ecu_row.addWidget(self.settings_btn)
        ecu_outer.addLayout(ecu_row)

        self.connection_summary_label = QLabel("", self.ecu_status_frame)
        self.connection_summary_label.setProperty("role", "muted")
        self.connection_summary_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px;")
        ecu_outer.addWidget(self.connection_summary_label)
        root.addWidget(self.ecu_status_frame)

        # 1b. Dedicated minimal modal Settings dialog (Flasher / Transport / Channel)
        self.settings_dialog = QDialog(self)
        self.settings_dialog.setWindowTitle("ECU Flasher Settings")
        self.settings_dialog.setModal(True)
        self.settings_dialog.resize(620, 175)
        self.settings_dialog.setMinimumWidth(540)
        sd_layout = QVBoxLayout(self.settings_dialog)
        sd_layout.setContentsMargins(14, 12, 14, 12)
        sd_layout.setSpacing(10)

        settings_form = QFormLayout()
        configure_form_layout(settings_form)
        settings_form.setVerticalSpacing(8)

        self.provider_combo = QComboBox(self.settings_dialog)
        self.provider_combo.setMinimumHeight(24)
        self.provider_combo.currentIndexChanged.connect(self._on_provider_changed)
        settings_form.addRow("Flasher:", self.provider_combo)

        self.transport_combo = QComboBox(self.settings_dialog)
        self.transport_combo.setMinimumHeight(24)
        self.transport_combo.currentIndexChanged.connect(self._on_transport_changed)
        settings_form.addRow("Transport:", self.transport_combo)

        ch_row = QHBoxLayout()
        ch_row.setSpacing(6)
        self.channel_edit = QLineEdit(self.settings_dialog)
        self.channel_edit.setMinimumHeight(24)
        self.channel_edit.setText(self._default_channel)
        self.channel_edit.setPlaceholderText("e.g. PCAN_USBBUS1")
        self.channel_edit.textChanged.connect(self._on_config_changed)
        self.detect_channel_btn = QPushButton("Detect...", self.settings_dialog)
        self.detect_channel_btn.setAutoDefault(False)
        self.detect_channel_btn.setDefault(False)
        self.detect_channel_btn.setToolTip(
            "Discover connected adapters or registered J2534 PassThru DLLs."
        )
        self.detect_channel_btn.clicked.connect(self._on_detect_channel_clicked)
        ch_row.addWidget(self.channel_edit, 1)
        ch_row.addWidget(self.detect_channel_btn)
        settings_form.addRow("Channel:", ch_row)

        self.kline_baud_label = QLabel("K-Line Read Baud:", self.settings_dialog)
        self.kline_baud_combo = QComboBox(self.settings_dialog)
        self.kline_baud_combo.setMinimumHeight(24)
        self.kline_baud_combo.currentIndexChanged.connect(self._on_kline_baud_changed)
        self.kline_baud_label.setVisible(False)
        self.kline_baud_combo.setVisible(False)
        settings_form.addRow(self.kline_baud_label, self.kline_baud_combo)

        sd_layout.addLayout(settings_form)
        sd_buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self.settings_dialog)
        self.settings_close_btn = sd_buttons.button(QDialogButtonBox.StandardButton.Close)
        assert self.settings_close_btn is not None
        self.settings_close_btn.setAutoDefault(False)
        self.settings_close_btn.setDefault(False)
        self.settings_close_btn.clicked.connect(self.settings_dialog.accept)
        sd_layout.addWidget(sd_buttons)

        # 2. Target ROM image card with automatic offline verification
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
            "Select a .bin ROM image (or open one in ROM Editor)"
        )
        self.browse_image_btn = QPushButton("Browse...", rom_box)
        self.browse_image_btn.setMinimumWidth(96)
        self.browse_image_btn.clicked.connect(self._on_browse_image)
        self.view_diff_btn = QPushButton("View Diff...", rom_box)
        self.view_diff_btn.setMinimumWidth(96)
        self.view_diff_btn.setToolTip(
            "Inspect table-by-table changes in the active ROM image before flashing."
        )
        self.view_diff_btn.clicked.connect(self._on_view_diff_clicked)
        file_row.addWidget(self.image_path_edit, 1)
        file_row.addWidget(self.view_diff_btn)
        file_row.addWidget(self.browse_image_btn)
        rom_layout.addLayout(file_row)

        self.rom_status_label = QLabel("", rom_box)
        self.rom_status_label.setProperty("role", "muted")
        self.rom_status_label.setWordWrap(True)
        rom_layout.addWidget(self.rom_status_label)

        audit_row = QHBoxLayout()
        audit_row.setSpacing(12)
        self.check_size_badge = QLabel("Size: --", rom_box)
        self.check_checksum_badge = QLabel("Checksums: --", rom_box)
        self.check_id_badge = QLabel("", rom_box)
        self.check_id_badge.setVisible(False)
        for badge in (self.check_size_badge, self.check_checksum_badge, self.check_id_badge):
            badge.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px;")
            audit_row.addWidget(badge)
        audit_row.addStretch(1)
        self.fix_checksums_btn = QPushButton("Recalculate Checksums", rom_box)
        self.fix_checksums_btn.setVisible(False)
        self.fix_checksums_btn.clicked.connect(self._on_recalculate_checksums_clicked)
        audit_row.addWidget(self.fix_checksums_btn)
        rom_layout.addLayout(audit_row)

        self.allow_supersession_checkbox = QCheckBox(
            "Allow declared ROM supersession (full write + backup)", rom_box
        )
        self.allow_supersession_checkbox.setChecked(False)
        self.allow_supersession_checkbox.setToolTip(
            "Permit flashing a declared ROM supersession onto a different ECU ROM ID. "
            "Requires full flash write, automatic readback backup, and pre-erase bootloader SHA-256 verification."
        )
        self.allow_supersession_checkbox.setVisible(bool(self._supersessions))
        self.allow_supersession_checkbox.toggled.connect(self._on_supersession_toggled)
        rom_layout.addWidget(self.allow_supersession_checkbox)

        self.supersession_detail_label = QLabel("", rom_box)
        self.supersession_detail_label.setWordWrap(True)
        self.supersession_detail_label.setProperty("role", "muted")
        self.supersession_detail_label.setStyleSheet(
            f"font-family: {MONO_CSS}; font-size: 11px;"
        )
        self.supersession_detail_label.setVisible(False)
        rom_layout.addWidget(self.supersession_detail_label)
        root.addWidget(rom_box)

        # 3. Four primary PCMflash-style buttons (neutral styling, no red accents)
        primary_row = QHBoxLayout()
        primary_row.setSpacing(10)
        self.identify_btn = QPushButton("Identify ECU", self)
        self.identify_btn.setToolTip(
            "Probe ECU ROM ID, MCU type, flash size, and battery voltage."
        )
        self.read_btn = QPushButton("Read ROM", self)
        self.read_btn.setToolTip("Read full ECU flash image and save it to disk.")
        self.write_btn = QPushButton("Write ROM", self)
        self.write_btn.setToolTip("Flash the selected ROM image to the ECU (asks for confirmation).")
        self.recover_btn = QPushButton("Recover ECU", self)
        self.recover_btn.setToolTip(
            "Recover an ECU in low-ROM bootloader using a full ROM image (asks for confirmation)."
        )
        for btn in (self.identify_btn, self.read_btn, self.write_btn, self.recover_btn):
            btn.setMinimumHeight(40)
            f = btn.font()
            f.setBold(True)
            btn.setFont(f)
            primary_row.addWidget(btn, 1)
        root.addLayout(primary_row)

        # 4. Compact secondary utilities row
        tools_row = QHBoxLayout()
        tools_row.setSpacing(8)
        self.read_eeprom_btn = QPushButton("Read EEPROM", self)
        self.read_eeprom_btn.setToolTip(
            "Read the ECU Serial EEPROM via the selected flasher backend."
        )
        self.write_eeprom_btn = QPushButton("Write EEPROM", self)
        self.write_eeprom_btn.setToolTip(
            "Write an ECU Serial EEPROM image with mandatory automatic pre-write backup."
        )
        self.reboot_ecu_btn = QPushButton("Reboot ECU", self)
        self.reboot_ecu_btn.setToolTip(
            "Reboot the ECU back into normal application mode."
        )
        self.verify_btn = QPushButton("Verify ECU", self)
        self.compare_btn = QPushButton("Compare ECU", self)
        self.open_readback_btn = QPushButton("Open Readback...", self)
        self.open_readback_btn.setEnabled(False)
        for btn in (
            self.read_eeprom_btn,
            self.write_eeprom_btn,
            self.reboot_ecu_btn,
            self.verify_btn,
            self.compare_btn,
            self.open_readback_btn,
        ):
            tools_row.addWidget(btn)
        tools_row.addStretch(1)
        root.addLayout(tools_row)

        # 5. Progress bar, Abort, Clear Log, and always-visible session log
        self.abort_btn = QPushButton("Abort", self)
        self.abort_btn.setEnabled(False)
        self.clear_log_btn = QPushButton("Clear Log", self)
        self.clear_log_btn.clicked.connect(lambda: self.log_box.clear())
        self._close_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        self.close_btn = self._close_box.button(QDialogButtonBox.StandardButton.Close)
        assert self.close_btn is not None

        for btn in (
            self.disconnect_bus_btn,
            self.settings_btn,
            self.identify_btn,
            self.view_diff_btn,
            self.browse_image_btn,
            self.fix_checksums_btn,
            self.read_btn,
            self.read_eeprom_btn,
            self.write_eeprom_btn,
            self.reboot_ecu_btn,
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
        self.read_btn.clicked.connect(self._on_read_clicked)
        self.read_eeprom_btn.clicked.connect(self._on_read_eeprom_clicked)
        self.write_eeprom_btn.clicked.connect(self._on_write_eeprom_clicked)
        self.reboot_ecu_btn.clicked.connect(self._on_reboot_ecu_clicked)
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
        self.log_box.setMinimumHeight(130)
        root.addWidget(self.log_box, 1)
        root.addWidget(self._close_box)

        self._refresh_target_display()
        self.refresh_providers()
        self._refresh_bus_conflict_banner()
        self._run_local_image_audit()
        self._sync_controls()

    # ------------------------------------------------------------------
    # Properties & settings helpers
    # ------------------------------------------------------------------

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
    def last_read_bytes(self) -> bytes | None:
        return self._last_read_bytes

    @property
    def last_read_path(self) -> Path | None:
        return self._last_read_path

    def set_checksum_verifier(self, verifier: Callable[[bytes], Any] | None) -> None:
        self._checksum_verifier = verifier
        self._run_local_image_audit()

    def open_settings_dialog(self) -> None:
        self.settings_dialog.open()
        self.settings_dialog.raise_()
        self.settings_dialog.activateWindow()

    def _on_config_changed(self, *_args: Any) -> None:
        tid = str(self.transport_combo.currentData() or "").strip()
        if tid:
            self._active_transport_id = tid
            self._channel_by_transport[tid] = self.channel_edit.text().strip()
        self._refresh_connection_summary()
        self._run_local_image_audit()
        self._sync_controls()

    def _on_transport_changed(self, *_args: Any) -> None:
        self._sync_channel_for_transport()
        self._on_config_changed()

    def _sync_channel_for_transport(self) -> None:
        prev_tid = self._active_transport_id
        new_tid = str(self.transport_combo.currentData() or "").strip()
        if prev_tid and prev_tid != new_tid:
            self._channel_by_transport[prev_tid] = self.channel_edit.text().strip()

        if new_tid == "j2534":
            self.channel_edit.setPlaceholderText(
                r"e.g. C:\Program Files\Scanmatik\smj2534.dll"
            )
        elif new_tid == "serial-kline":
            self.channel_edit.setPlaceholderText("e.g. COM4 or /dev/ttyUSB0")
        else:
            self.channel_edit.setPlaceholderText("e.g. PCAN_USBBUS1")

        if new_tid != prev_tid:
            restored = self._channel_by_transport.get(new_tid, "")
            if not restored and new_tid == "j2534" and not self._j2534_autofill_attempted:
                self._j2534_autofill_attempted = True
                if self._transport_registry is not None:
                    tp = self._transport_registry.get("j2534")
                    if tp is not None and callable(getattr(tp, "discover", None)):
                        try:
                            devices = tp.discover()
                        except Exception:
                            devices = []
                        if devices:
                            restored = devices[0].channel
                            self._channel_by_transport[new_tid] = restored
            if restored or new_tid in ("j2534", "serial-kline"):
                self.channel_edit.blockSignals(True)
                self.channel_edit.setText(restored)
                self.channel_edit.blockSignals(False)
            self._active_transport_id = new_tid

    def _on_detect_channel_clicked(self) -> None:
        tid = str(self.transport_combo.currentData() or "").strip()
        if not tid or self._transport_registry is None:
            self._append_log("No transport plugin available for adapter discovery.")
            return
        tp = self._transport_registry.get(tid)
        if tp is None or not callable(getattr(tp, "discover", None)):
            self._append_log(f"Transport {tid!r} does not support automatic discovery.")
            return
        try:
            devices = list(tp.discover())
        except Exception as exc:
            self._append_log(f"Adapter discovery failed ({tid}): {exc}")
            return
        if not devices:
            self._append_log(f"No adapters discovered for transport {tid!r}.")
            return
        if len(devices) == 1:
            dev = devices[0]
            if dev.label:
                self._channel_labels[dev.channel] = dev.label
            self.channel_edit.setText(dev.channel)
            self._append_log(f"Detected adapter: {dev.label} ({dev.channel})")
            return
        labels = [f"{d.label}  [{d.channel}]" for d in devices]
        picked, ok = QInputDialog.getItem(
            self.settings_dialog,
            "Select Adapter",
            "Discovered adapters:",
            labels,
            0,
            False,
        )
        if ok and picked in labels:
            dev = devices[labels.index(picked)]
            if dev.label:
                self._channel_labels[dev.channel] = dev.label
            self.channel_edit.setText(dev.channel)
            self._append_log(f"Selected adapter: {dev.label} ({dev.channel})")

    def _refresh_kline_baud_controls(self, prov: FlashProvider | None) -> None:
        options_fn = getattr(prov, "read_baud_options", None) if prov is not None else None
        set_fn = getattr(prov, "set_read_baudrate", None) if prov is not None else None
        if not (callable(options_fn) and callable(set_fn)):
            self.kline_baud_label.setVisible(False)
            self.kline_baud_combo.setVisible(False)
            return
        options = tuple((str(lbl), int(baud)) for lbl, baud in options_fn())
        current_baud = int(getattr(prov, "read_baudrate", options[0][1] if options else 10_400))
        self.kline_baud_combo.blockSignals(True)
        self.kline_baud_combo.clear()
        sel_idx = 0
        for idx, (label, baud) in enumerate(options):
            self.kline_baud_combo.addItem(label, baud)
            if baud == current_baud:
                sel_idx = idx
        self.kline_baud_combo.setCurrentIndex(sel_idx)
        self.kline_baud_combo.blockSignals(False)
        self.kline_baud_label.setVisible(True)
        self.kline_baud_combo.setVisible(True)

    def _on_kline_baud_changed(self, *_args: Any) -> None:
        prov = self.selected_provider()
        set_fn = getattr(prov, "set_read_baudrate", None) if prov is not None else None
        val = self.kline_baud_combo.currentData()
        if callable(set_fn) and val is not None:
            try:
                set_fn(int(val))
            except Exception as exc:
                self._append_log(f"Failed to set K-Line read baud: {exc}")
        self._refresh_connection_summary()

    def _refresh_connection_summary(self) -> None:
        prov = self.selected_provider()
        if prov is None:
            self.connection_summary_label.setText("No backend selected")
            return
        short_name = {
            "j2534.uds": "UDS CAN",
        }.get(prov.provider_id, prov.display_name)
        parts = [short_name]
        if callable(getattr(prov, "read_baud_options", None)):
            baud = int(getattr(prov, "read_baudrate", 10_400))
            parts.append(f"{baud} bps")
        ch = self.channel_edit.text().strip()
        if ch:
            if ch.lower().endswith(".dll"):
                parts.append(ch.replace("\\", "/").rsplit("/", 1)[-1])
            else:
                friendly = self._channel_labels.get(ch, "").strip()
                if friendly and ch not in friendly:
                    parts.append(f"{friendly} ({ch})")
                elif friendly:
                    parts.append(friendly)
                else:
                    parts.append(ch)
        self.connection_summary_label.setText(" · ".join(parts))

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
            self.ecu_boot_badge.setVisible(False)
        else:
            size_part = f" · {_format_size(ident.rom_size)}" if ident.rom_size > 0 else ""
            mcu_part = f" · {ident.mcu}" if ident.mcu else ""
            self.ecu_id_badge.setText(f"ECU: {ident.display_id}{mcu_part}{size_part}")
            tip_parts = [f"ECU ID: {ident.ecu_id or ident.display_id}"]
            if ident.rom_id:
                tip_parts.append(f"ROM ID: {ident.rom_id}")
            for k, v in (ident.extra or {}).items():
                tip_parts.append(f"{k}: {v}")
            self.ecu_id_badge.setToolTip("\n".join(tip_parts))
            self.ecu_boot_badge.setVisible(bool(ident.in_bootloader))
        if eff_v is None:
            self.ecu_vbat_badge.setText("VBAT: --")
            self.ecu_vbat_badge.setStyleSheet(f"font-family: {MONO_CSS};")
        else:
            self.ecu_vbat_badge.setText(f"VBAT: {eff_v:.2f} V")
            if eff_v < 11.0:
                self.ecu_vbat_badge.setStyleSheet(
                    f"font-family: {MONO_CSS}; font-weight: 600; color: #F87171;"
                )
            else:
                self.ecu_vbat_badge.setStyleSheet(f"font-family: {MONO_CSS};")

    def _refresh_target_display(self) -> None:
        if not self._target_image:
            self.image_path_edit.clear()
            self.image_path_edit.setToolTip("")
            self.rom_status_label.setText("No ROM image selected.")
            return
        sha8 = hashlib.sha256(self._target_image).hexdigest()[:8].upper()
        lbl = self._target_label or f"ROM ({_format_size(len(self._target_image))})"
        self.image_path_edit.setText(lbl)
        self.image_path_edit.setToolTip(
            f"{lbl} ({_format_size(len(self._target_image))}, SHA-256: {sha8})"
        )
        parts: list[str] = [_format_size(len(self._target_image)), f"SHA-256: {sha8}"]
        if self._rom_definition is not None:
            parts.append(self._rom_definition.rom_id.xmlid)
        if self._target_dirty:
            parts.append("unsaved edits")
        if self._target_mirror_mismatches > 0:
            parts.append(f"{self._target_mirror_mismatches} mirror mismatch(es)")
        self.rom_status_label.setText(" · ".join(parts))

    def _set_badge(self, label: QLabel, text: str, level: str = "normal", tooltip: str = "") -> None:
        colors = {
            "normal": "",
            "warn": " color: #FBBF24;",
            "bad": " color: #F87171; font-weight: 600;",
        }
        label.setText(text)
        label.setToolTip(tooltip)
        label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px;{colors.get(level, '')}")

    def _can_recalculate_checksums(self) -> bool:
        if not self._target_image:
            return False
        if self._rom_definition is not None:
            if (
                resolve_checksum_provider(
                    self._rom_definition, registry=self._checksum_registry
                )
                is not None
                or self._rom_definition.checksum_layout is not None
            ):
                return True
        prov = self.selected_provider()
        return prov is not None and callable(getattr(prov, "recalculate_image_checksums", None))

    def recalculate_target_checksums(self) -> tuple[bool, str, str]:
        """Recalculate checksums on the in-memory target image and refresh audit state."""
        if not self._can_recalculate_checksums():
            return False, self._last_checksum_text, ""
        prov = self.selected_provider()
        prov_recalc = getattr(prov, "recalculate_image_checksums", None) if prov is not None else None
        sup_splice = (
            self._active_supersession.splice_offset
            if (
                self._active_supersession is not None
                and self.allow_supersession_checkbox.isChecked()
                and 0 < self._active_supersession.splice_offset <= len(self._target_image)
            )
            else 0
        )
        orig_prefix = self._target_image[:sup_splice] if sup_splice > 0 else b""
        eff_def = (
            _definition_without_stock_prefix(self._rom_definition)
            if (sup_splice > 0 and self._rom_definition is not None)
            else self._rom_definition
        )
        try:
            cs_provider = (
                resolve_checksum_provider(
                    eff_def, registry=self._checksum_registry
                )
                if eff_def is not None
                else None
            )
            if cs_provider is not None and eff_def is not None:
                updated = recalculate_rom_definition_checksums(
                    self._target_image,
                    eff_def,
                    registry=self._checksum_registry,
                )
                if callable(prov_recalc):
                    try:
                        updated = bytes(prov_recalc(updated))
                        updated = recalculate_rom_definition_checksums(
                            updated,
                            eff_def,
                            registry=self._checksum_registry,
                        )
                    except Exception:
                        pass
            elif eff_def is not None and eff_def.checksum_layout is not None:
                updated = recalc_rom_checksums(
                    self._target_image, eff_def.checksum_layout
                )
                if callable(prov_recalc):
                    try:
                        updated = bytes(prov_recalc(updated))
                        updated = recalc_rom_checksums(
                            updated, eff_def.checksum_layout
                        )
                    except Exception:
                        pass
            elif callable(prov_recalc):
                updated = bytes(prov_recalc(self._target_image))
            else:
                return False, self._last_checksum_text, ""
        except Exception as exc:
            self._append_log(f"Checksum recalculation failed: {exc}")
            return False, f"Error: {exc}", ""
        if sup_splice > 0:
            updated = orig_prefix + bytes(updated)[sup_splice:]
        self._target_image = bytes(updated)
        sha8 = hashlib.sha256(self._target_image).hexdigest()[:8].upper()
        self._refresh_target_display()
        self._run_local_image_audit()
        self._append_log(
            f"Checksums recalculated in memory (SHA-256: {sha8}; file on disk unchanged)."
        )
        return self._last_checksum_valid, self._last_checksum_text, sha8

    def _on_recalculate_checksums_clicked(self) -> None:
        self.recalculate_target_checksums()

    def _run_local_image_audit(self) -> None:
        """Offline check of target ROM: size (hard), checksums (hard), ROM ID (warning only)."""
        prov = self.selected_provider()
        caps = provider_capabilities(prov) if prov is not None else None
        ident = self._last_identity
        img = self._target_image

        self._last_size_ok = True
        self._last_size_blocker = ""
        self._last_rom_id_warning = ""
        self._last_rom_id_mismatch = False
        self._detected_supersession = None
        self._active_supersession = None
        self._supersession_detail = ""
        self._last_checksum_valid = True
        self._last_checksum_text = "Checksums: --"

        if not img:
            self._set_badge(self.check_size_badge, "Size: --", "normal")
            self._set_badge(self.check_checksum_badge, "Checksums: --", "normal")
            self.check_id_badge.setVisible(False)
            self.supersession_detail_label.setVisible(False)
            self.fix_checksums_btn.setVisible(False)
            return

        # 1. Size check (hard constraint against probed ECU size or declared expected ROM sizes)
        size_str = _format_size(len(img))
        if ident is not None and ident.rom_size > 0 and len(img) != ident.rom_size:
            self._last_size_ok = False
            self._last_size_blocker = (
                f"ROM size mismatch: image is {size_str}, ECU requires {_format_size(ident.rom_size)}."
            )
        elif caps is not None and caps.expected_rom_sizes and len(img) not in caps.expected_rom_sizes:
            expected_str = " / ".join(_format_size(s) for s in caps.expected_rom_sizes)
            self._last_size_ok = False
            self._last_size_blocker = (
                f"ROM size {size_str} is not supported by this flasher ({expected_str})."
            )
        if self._last_size_ok:
            self._set_badge(self.check_size_badge, f"Size: {size_str}", "normal")
        else:
            self._set_badge(
                self.check_size_badge,
                f"Size mismatch ({size_str})",
                "bad",
                self._last_size_blocker,
            )

        # 2. ROM ID comparison & declared supersession detection
        allow_sup_checked = bool(self.allow_supersession_checkbox.isChecked())
        if self._rom_definition is not None and ident is not None and not ident.in_bootloader:
            xmlid = self._rom_definition.rom_id.xmlid
            ecu_tag = ident.rom_id or ident.ecu_id
            part_prefixes = caps.ecu_part_prefixes if caps is not None else ()
            if ecu_tag and not _ids_compatible(ecu_tag, xmlid, part_prefixes=part_prefixes):
                self._last_rom_id_mismatch = True
                matched_sup = find_supersession(
                    self._supersessions,
                    ecu_tag,
                    xmlid,
                    part_prefixes=part_prefixes,
                )
                if matched_sup is None and self._rom_definition.rom_id.ecu_id:
                    matched_sup = find_supersession(
                        self._supersessions,
                        ecu_tag,
                        self._rom_definition.rom_id.ecu_id,
                        part_prefixes=part_prefixes,
                    )
                self._detected_supersession = matched_sup
                if matched_sup is not None:
                    self._supersession_detail = _format_supersession_detail(matched_sup)
                    self.supersession_detail_label.setText(self._supersession_detail)
                    self.supersession_detail_label.setVisible(True)
                    if allow_sup_checked:
                        self._active_supersession = matched_sup
                        self._last_rom_id_warning = self._supersession_detail
                    else:
                        self._last_rom_id_warning = (
                            f"ROM ID differs from ECU ({ecu_tag} -> {xmlid}). "
                            f"Declared supersession available ({matched_sup.source} -> {matched_sup.target}); "
                            "enable 'Allow declared ROM supersession' to run full-write supersession gates."
                        )
                else:
                    self.supersession_detail_label.setVisible(False)
                    self._last_rom_id_warning = (
                        f"ROM ID differs from ECU ({ecu_tag} -> {xmlid}). "
                        f"Proceed only if the software is compatible with this hardware."
                    )
                self._set_badge(
                    self.check_id_badge,
                    f"ROM ID: {xmlid} (ECU: {ecu_tag})",
                    "warn",
                    self._last_rom_id_warning,
                )
                self.check_id_badge.setVisible(True)
            else:
                self.check_id_badge.setVisible(False)
                self.supersession_detail_label.setVisible(False)
        else:
            self.check_id_badge.setVisible(False)
            self.supersession_detail_label.setVisible(False)

        # 3. Checksums (hard constraint; ignores immutable low-ROM < protected_prefix_bytes)
        sup_active = allow_sup_checked and (self._active_supersession is not None)
        prot_end = max(
            0,
            int(caps.protected_prefix_bytes) if caps is not None else 0,
            int(self._active_supersession.splice_offset)
            if (sup_active and self._active_supersession is not None)
            else 0,
        )
        cs_def = (
            _definition_without_stock_prefix(self._rom_definition)
            if (sup_active and self._rom_definition is not None)
            else self._rom_definition
        )
        cs_report: ChecksumReport | None = None
        cs_from_provider_fallback = False
        cs_bool: bool | None = None
        cs_err = ""
        try:
            if self._checksum_verifier is not None:
                vres = self._checksum_verifier(img)
                if isinstance(vres, ChecksumReport):
                    cs_report = vres
                elif isinstance(vres, bool):
                    cs_bool = vres
            elif cs_def is not None:
                cs_report = verify_rom_definition_checksums(
                    img, cs_def, registry=self._checksum_registry
                )
                if cs_report is None and cs_def.checksum_layout is not None:
                    cs_report = verify_rom_checksums(
                        img, cs_def.checksum_layout
                    )
                if (
                    cs_report is None
                    and prov is not None
                    and callable(getattr(prov, "verify_image_checksums", None))
                ):
                    maybe_rep = prov.verify_image_checksums(img)  # type: ignore[attr-defined]
                    if isinstance(maybe_rep, ChecksumReport):
                        cs_report = maybe_rep
                        cs_from_provider_fallback = True
            elif prov is not None and callable(getattr(prov, "verify_image_checksums", None)):
                maybe_rep = prov.verify_image_checksums(img)  # type: ignore[attr-defined]
                if isinstance(maybe_rep, ChecksumReport):
                    cs_report = maybe_rep
                    cs_from_provider_fallback = True
        except Exception as exc:
            cs_err = str(exc)

        if cs_err:
            self._last_checksum_valid = False
            self._last_checksum_text = f"Checksums: error ({cs_err})"
            self._set_badge(self.check_checksum_badge, "Checksums: error", "bad", cs_err)
        elif cs_report is not None:
            writable_bad = [d for d in cs_report.mismatches if d.field >= prot_end]
            ignored_low = [d for d in cs_report.mismatches if d.field < prot_end]
            writable_total = sum(1 for d in cs_report.domains if d.field >= prot_end)
            if writable_total <= 0:
                self._last_checksum_valid = False
                self._last_checksum_text = "Checksums: 0 writable domains"
                self._set_badge(self.check_checksum_badge, self._last_checksum_text, "bad")
            elif not writable_bad:
                self._last_checksum_valid = True
                if cs_from_provider_fallback:
                    self._last_checksum_text = "Checksums: dual-SUM16 OK (load ROM defs for runtime32)"
                    tip = (
                        f"{cs_report.layout_key}: {writable_total} bootloader domain(s) valid; "
                        "load a ROM definition pack to verify runtime32 checksums as well."
                    )
                    self._set_badge(self.check_checksum_badge, self._last_checksum_text, "warn", tip)
                else:
                    self._last_checksum_text = f"Checksums: OK ({writable_total}/{writable_total})"
                    tip = (
                        f"{cs_report.layout_key}: {writable_total} writable domain(s) valid"
                        + (
                            f"; ignored immutable low-ROM < 0x{prot_end:X}: "
                            + ", ".join(f"{d.key}={d.stored:#x}/{d.calculated:#x}" for d in ignored_low)
                            if ignored_low
                            else ""
                        )
                    )
                    self._set_badge(self.check_checksum_badge, self._last_checksum_text, "normal", tip)
            else:
                self._last_checksum_valid = False
                bad_keys = ", ".join(d.key for d in writable_bad)
                self._last_checksum_text = f"Checksums: invalid ({bad_keys})"
                tip = "Writable checksum mismatch: " + ", ".join(
                    f"{d.key}={d.stored:#x}/{d.calculated:#x}" for d in writable_bad
                )
                self._set_badge(self.check_checksum_badge, self._last_checksum_text, "bad", tip)
        elif cs_bool is True:
            self._last_checksum_valid = True
            self._last_checksum_text = "Checksums: OK"
            self._set_badge(self.check_checksum_badge, self._last_checksum_text, "normal")
        elif cs_bool is False:
            self._last_checksum_valid = False
            self._last_checksum_text = "Checksums: invalid"
            self._set_badge(self.check_checksum_badge, self._last_checksum_text, "bad")
        else:
            self._last_checksum_valid = False
            self._last_checksum_text = "Checksums: no definition"
            self._set_badge(
                self.check_checksum_badge,
                self._last_checksum_text,
                "bad",
                "No checksum definition matched this ROM image.",
            )

        self.fix_checksums_btn.setVisible(
            (not self._last_checksum_valid) and self._can_recalculate_checksums()
        )

    # ------------------------------------------------------------------
    # Live bus conflict & provider/transport management
    # ------------------------------------------------------------------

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
                f"Live CAN bus conflict: {eff_reason}. Disconnect live telemetry before flashing."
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

    def _best_matching_provider_id(self) -> str:
        """Return the highest-scoring registered FlashProvider for the active ROM, if any."""
        providers = self._registry.providers()
        if len(providers) <= 1:
            return providers[0].provider_id if providers else ""
        rom_def = self._rom_definition
        img_len = len(self._target_image)
        if rom_def is None and img_len <= 0:
            return ""

        def _score(prov: FlashProvider) -> int:
            caps = provider_capabilities(prov)
            score = 0
            pid_low = prov.provider_id.strip().lower()
            haystack = " ".join(
                (
                    pid_low,
                    prov.display_name.lower(),
                    *(str(e).lower() for e in (prov.supported_ecus or ())),
                )
            )
            if rom_def is not None:
                rid = rom_def.rom_id
                id_candidates = [
                    s.strip().upper()
                    for s in (rid.ecu_id, rid.xmlid, rid.case_id)
                    if s and s.strip()
                ]
                if caps.ecu_part_prefixes and any(
                    cand.startswith(pref.strip().upper())
                    for cand in id_candidates
                    for pref in caps.ecu_part_prefixes
                    if pref and pref.strip()
                ):
                    score += 40
                def _has_token(tok_str: str) -> bool:
                    t_low = tok_str.strip().lower()
                    return len(t_low) >= 3 and (
                        re.search(
                            rf"(?<![a-z0-9]){re.escape(t_low)}(?![a-z0-9])",
                            haystack,
                        )
                        is not None
                    )

                for tok in (rid.memmodel, rid.flash_method, rid.checksum_module):
                    if _has_token(tok):
                        score += 30
                for tok in (rid.make, rid.model):
                    if _has_token(tok):
                        score += 20
                for tok in (rid.ecu_id, rid.xmlid):
                    if _has_token(tok):
                        score += 10
                eff_size = img_len if img_len > 0 else rid.file_size
                if eff_size > 0 and caps.expected_rom_sizes and eff_size in caps.expected_rom_sizes:
                    score += 15
            elif img_len > 0 and caps.expected_rom_sizes and img_len in caps.expected_rom_sizes:
                score += 15

            if score > 0:
                if caps.write_hardware_qualified:
                    score += 5
                if pid_low != "j2534.uds":
                    score += 2
            return score

        scored = [(_score(prov), idx, prov.provider_id) for idx, prov in enumerate(providers)]
        first_score = scored[0][0]
        best_score, _best_idx, best_pid = max(scored, key=lambda item: (item[0], -item[1]))
        if best_score > first_score:
            return best_pid
        return ""

    def refresh_providers(self) -> None:
        current = self.selected_provider()
        prev_id = current.provider_id if current is not None else ""
        self.provider_combo.blockSignals(True)
        self.provider_combo.clear()
        for prov in self._registry.providers():
            self.provider_combo.addItem(prov.display_name, prov.provider_id)
        if prev_id:
            self.select_provider(prev_id)
        else:
            best_id = self._best_matching_provider_id()
            if best_id:
                self.select_provider(best_id)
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
        self._refresh_transport_combo(prov)
        self._sync_channel_for_transport()
        self._refresh_kline_baud_controls(prov)
        self._refresh_bus_conflict_banner()
        self._refresh_connection_summary()
        self._run_local_image_audit()
        self._sync_controls()

    def set_target_image(
        self,
        image: bytes | bytearray,
        *,
        rom_definition: RomDefinition | None | Any = _UNSET,
        reference_image: bytes | bytearray | None | Any = _UNSET,
        active_rom_session: RomSession | None | Any = _UNSET,
        label: str = "",
        dirty: bool = False,
        mirror_mismatches: int = 0,
    ) -> None:
        self._target_image = bytes(image)
        if reference_image is not _UNSET:
            self._reference_image = bytes(reference_image) if reference_image is not None else None
        if active_rom_session is not _UNSET:
            self._active_rom_session = active_rom_session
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
        self._target_label = label or f"ROM ({_format_size(len(self._target_image))})"
        self._target_dirty = bool(dirty)
        self._target_mirror_mismatches = int(mirror_mismatches)
        self.allow_supersession_checkbox.blockSignals(True)
        self.allow_supersession_checkbox.setChecked(False)
        self.allow_supersession_checkbox.blockSignals(False)
        self._refresh_target_display()
        self._run_local_image_audit()
        self._sync_controls()

    def _can_view_diff(self) -> bool:
        sess = self._active_rom_session
        if sess is None:
            return False
        return bool(
            sess.has_compare
            or sess.total_modified_cells() > 0
            or sess.modified_byte_count() > 0
        )

    def _on_diff_session_changed(self) -> None:
        sess = self._active_rom_session
        if sess is not None:
            self._target_image = bytes(sess.working)
            self._reference_image = bytes(sess.stock_bytes)
            self._target_dirty = bool(sess.is_dirty)
            self._target_mirror_mismatches = len(sess.check_mirror_parity(source="current"))
            dirty_suffix = " (unsaved edits)" if self._target_dirty else ""
            self._target_label = (
                f"{sess.definition.rom_id.xmlid} (active editor ROM{dirty_suffix})"
            )
            self._refresh_target_display()
            self._run_local_image_audit()
            self._sync_controls()
        if self._on_active_rom_changed is not None:
            try:
                self._on_active_rom_changed()
            except Exception:
                pass

    def _on_view_diff_clicked(self) -> None:
        sess = self._active_rom_session
        if sess is None:
            return
        from nulz.qt_ui.rom.dialogs import RomDiffSummaryDialog

        dlg = RomDiffSummaryDialog(
            sess,
            on_changed=self._on_diff_session_changed,
            parent=self,
        )
        dlg.exec()

    def _on_supersession_toggled(self, _checked: bool) -> None:
        self._run_local_image_audit()

    def current_policy(
        self, *, dry_run: bool = False, operation: FlashOperation = "write"
    ) -> FlashPolicy:
        prov = self.selected_provider()
        caps = provider_capabilities(prov) if prov is not None else None
        if operation == "recovery":
            return FlashPolicy(
                read_only=False,
                dry_run=bool(dry_run),
                allow_unqualified_write=False,
                allow_declared_supersession=False,
                require_checksum=True,
                require_rom_id_match=False,
                require_size_match=True,
                require_readback_backup=False,
                verify_after_write=not bool(caps and caps.self_verifying_write),
                require_confirmation_token=False,
                min_battery_voltage=_VBAT_HARD_FLOOR_V,
                backup_dir=None,
            )
        allow_sup = bool(self.allow_supersession_checkbox.isChecked())
        require_id = bool(allow_sup or self._rom_definition is not None)
        backup_dir: Path | None = None
        if allow_sup:
            rom_dir = self._get_dir("rom") if self._get_dir is not None else ""
            backup_dir = Path(rom_dir) if rom_dir else Path.cwd()
        return FlashPolicy(
            read_only=False,
            dry_run=bool(dry_run),
            allow_unqualified_write=False,
            allow_declared_supersession=allow_sup,
            require_checksum=True,
            require_rom_id_match=require_id,
            require_size_match=True,
            require_readback_backup=allow_sup,
            verify_after_write=not bool(caps and caps.self_verifying_write),
            require_confirmation_token=allow_sup,
            min_battery_voltage=_VBAT_HARD_FLOOR_V,
            backup_dir=backup_dir,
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
            self.detect_channel_btn,
            self.kline_baud_combo,
            self.browse_image_btn,
            self.fix_checksums_btn,
            self.allow_supersession_checkbox,
        ):
            widget.setEnabled(not active)

        can_diff = (not active) and self._can_view_diff()
        self.view_diff_btn.setEnabled(can_diff)
        if can_diff:
            self.view_diff_btn.setToolTip(
                "Inspect table-by-table changes in the active ROM image before flashing."
            )
        else:
            self.view_diff_btn.setToolTip(
                "Available when the active ROM Editor session has edits or a compare ROM."
            )

        self.disconnect_bus_btn.setEnabled(not active)
        self.settings_btn.setEnabled(not active)
        self.identify_btn.setEnabled(can_run)
        self.read_btn.setEnabled(can_run and bool(caps and caps.supports_read))
        eep_capable = bool(caps and caps.supports_eeprom)
        has_eeprom = prov is not None and callable(getattr(prov, "read_eeprom", None)) and (
            eep_capable or getattr(caps, "eeprom_size", 0) == 0
        )
        has_write_eeprom = prov is not None and callable(getattr(prov, "write_eeprom", None)) and (
            eep_capable or getattr(caps, "eeprom_size", 0) == 0
        )
        eep_desc = (caps.eeprom_description or "").strip() if caps is not None else ""
        eep_size = max(0, int(caps.eeprom_size)) if caps is not None else 0
        if has_eeprom:
            eep_label = eep_desc or (f"{_format_size(eep_size)} Serial EEPROM" if eep_size > 0 else "ECU Serial EEPROM")
            self.read_eeprom_btn.setToolTip(f"Read {eep_label} via the selected flasher backend.")
        if has_write_eeprom:
            eep_label = eep_desc or (f"{_format_size(eep_size)} Serial EEPROM" if eep_size > 0 else "ECU Serial EEPROM")
            self.write_eeprom_btn.setToolTip(
                f"Write {eep_label} image with mandatory automatic pre-write backup."
            )
        self.read_eeprom_btn.setVisible(has_eeprom)
        self.read_eeprom_btn.setEnabled(can_run and has_eeprom)
        self.write_eeprom_btn.setVisible(has_write_eeprom)
        self.write_eeprom_btn.setEnabled(can_run and has_write_eeprom)
        has_reboot_ecu = prov is not None and callable(getattr(prov, "reboot_ecu", None)) and (
            bool(caps and caps.supports_reboot) or caps is None or not hasattr(caps, "supports_reboot")
        )
        self.reboot_ecu_btn.setVisible(has_reboot_ecu)
        self.reboot_ecu_btn.setEnabled(can_run and has_reboot_ecu)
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
        self.abort_btn.setEnabled(active and not ponr)
        if active and ponr:
            self.abort_btn.setToolTip(
                "Abort locked during active flash erase/write to prevent corrupting the ECU."
            )
        else:
            self.abort_btn.setToolTip("Cancel the current operation at the next safe checkpoint.")
        self.close_btn.setEnabled(not active)

    # ------------------------------------------------------------------
    # Thread-safe progress, logging & transport helpers
    # ------------------------------------------------------------------

    def _append_log(self, text: str) -> None:
        dashboard_log.flasher_logger().info("%s", text)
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
                last is not None
                and last[0] == prog.state
                and not is_boundary
                and not block_changed
                and (now - last[1]) < 0.04
            ):
                return
            self._last_progress_emit = (prog.state, now, prog.block_index)
        self._emit_safe(self._signals.progress, prog)

    def _handle_state_changed(self, state: str, _active: bool) -> None:
        if self._closed:
            return
        self._current_state = state  # type: ignore[assignment]
        self.state_label.setText(f"State: {state.upper()}")
        self._sync_controls()

    def _handle_progress(self, prog: FlashProgress) -> None:
        if self._closed:
            return
        self._current_state = prog.state
        self.state_label.setText(f"State: {prog.state.upper()}")
        if prog.bytes_total > 0:
            pct = max(0, min(100, int(round(100.0 * prog.bytes_done / prog.bytes_total))))
            self.progress_bar.setValue(pct)
            blk_suffix = (
                f" · blk {prog.block_index}/{prog.block_total}"
                if prog.block_index is not None
                and prog.block_total is not None
                and prog.block_total > 0
                else ""
            )
            elapsed = time.monotonic() - self._op_started_at if self._op_started_at > 0 else 0.0
            if elapsed >= 0.4 and 0 < prog.bytes_done < prog.bytes_total:
                rate_kib = (prog.bytes_done / 1024.0) / elapsed
                rem_s = max(0.0, (prog.bytes_total - prog.bytes_done) / (prog.bytes_done / elapsed))
                rem_m, rem_sec = divmod(int(round(rem_s)), 60)
                eta = f"{rem_m}m {rem_sec:02d}s" if rem_m > 0 else f"{rem_sec}s"
                self.progress_bar.setFormat(f"%p%{blk_suffix}  ({rate_kib:.1f} KB/s, ETA {eta})")
            else:
                self.progress_bar.setFormat(f"%p%{blk_suffix}")
        if prog.message:
            state_changed = prog.state != self._last_progress_state
            block_changed = (
                prog.block_index is not None and prog.block_index != self._last_progress_block
            )
            is_final = prog.bytes_total > 0 and prog.bytes_done >= prog.bytes_total
            # During ROM read, show per-block progress in the progress bar without spamming the session log.
            log_block_change = block_changed and prog.state != "reading"
            if state_changed or log_block_change or is_final or prog.bytes_total == 0:
                self._append_log(f"[{prog.state.upper()}] {prog.message}")
            self._last_progress_state = prog.state
            self._last_progress_block = prog.block_index
        self._sync_controls()

    def _snapshot_transport_selection(self) -> tuple[str, str]:
        tid = str(self.transport_combo.currentData() or "").strip()
        channel = self.channel_edit.text().strip()
        return tid, channel

    def _open_connection(
        self,
        prov: FlashProvider,
        *,
        transport_id: str | None = None,
        channel: str | None = None,
    ) -> tuple[Any, bool]:
        if self._connection_factory is not None:
            return self._connection_factory(prov), False
        caps = provider_capabilities(prov)
        if caps.supported_transports == ("simulated",):
            return None, False
        if self._transport_registry is None:
            raise RuntimeError(
                f"No transport registry configured for provider {prov.provider_id!r}."
            )
        tid = str(self.transport_combo.currentData() or "").strip() if transport_id is None else transport_id.strip()
        if not tid:
            raise RuntimeError(
                f"No compatible transport selected for provider {prov.provider_id!r}."
            )
        try:
            tp = self._transport_registry.get(tid)
        except KeyError as exc:
            raise RuntimeError(f"Transport plugin {tid!r} is not registered.") from exc
        if tp is None:
            raise RuntimeError(f"Transport plugin {tid!r} is not registered.")
        ch = self.channel_edit.text().strip() if channel is None else channel.strip()
        can_bitrate = self._default_bitrate if self._default_bitrate >= 50_000 else 500_000
        pref_fn = getattr(prov, "preferred_transport_config", None)
        pref_cfg = pref_fn(tid, ch) if callable(pref_fn) else None
        if isinstance(pref_cfg, TransportConfig):
            cfg = pref_cfg
        elif tid == "serial-kline":
            cfg = TransportConfig(
                provider_id=tid,
                channel=ch,
                interface="kline",
                protocol="kline",
                bitrate=10_400,
                listen_only=False,
            )
        elif tid == "j2534":
            cfg = TransportConfig(
                provider_id=tid,
                channel=ch,
                interface="can",
                protocol="can",
                bitrate=can_bitrate,
                listen_only=False,
            )
        else:
            iface = self._default_interface if tid == self._default_transport_provider else ""
            if tid == "python-can":
                ch_u = ch.upper()
                if ch_u.startswith("PCAN_"):
                    iface = "pcan"
                elif ch.startswith("vcan"):
                    iface = "virtual" if self._default_interface.lower() == "virtual" else "socketcan"
                elif ch.startswith(("can", "slcan")):
                    iface = "socketcan"
            cfg = TransportConfig(
                provider_id=tid,
                channel=ch,
                interface=iface,
                protocol="can",
                bitrate=can_bitrate,
                listen_only=False,
                reset_channel=self._default_reset_channel if tid == "python-can" else False,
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

    def _log_compare_report(self, report: FlashCompareReport) -> None:
        self._append_log(
            f"Compare: ECU {_format_size(report.ecu_size)} (SHA-256: {report.ecu_sha256[:12]}) vs "
            f"image {_format_size(report.image_size)} (SHA-256: {report.image_sha256[:12]})"
        )
        if report.identical:
            return
        prov = self.selected_provider()
        prot_end = provider_capabilities(prov).protected_prefix_bytes if prov is not None else 0
        if (
            prot_end > 0
            and report.ecu_size == report.image_size
            and report.diff_regions
            and all((r.offset + r.length) <= prot_end for r in report.diff_regions)
            and not report.diff_regions_truncated
        ):
            self._append_log(
                f"Writable flash [0x{prot_end:X}..end] is identical "
                f"(only immutable low-ROM < 0x{prot_end:X} differs)."
            )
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

    # ------------------------------------------------------------------
    # Worker lifecycle
    # ------------------------------------------------------------------

    def _begin_worker(
        self,
        *,
        operation: FlashOperation,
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
                    res = FlashSessionOutcome(
                        ok=False,
                        operation=operation,
                        state="error",
                        error=str(exc),
                    )
                self._emit_safe(self._signals.op_finished, seq, res)
            finally:
                with self._signal_lock:
                    self._worker_running = False
                    if self._defer_signal_delete:
                        try:
                            self._signals.worker_exited.emit()
                        except RuntimeError:
                            pass

        th = threading.Thread(target=_runner, name=f"nulz-flash-{seq}", daemon=True)
        self._worker_thread = th
        th.start()
        return seq

    def _finish_worker_common(self, seq: int, result: Any) -> None:
        self._operation_active = False
        self._worker_thread = None
        self._cancel_event = None
        if self._pending_op_seq == seq:
            self._pending_result = result
            self._pending_done = True
        if self._on_flashing_active_changed is not None:
            self._on_flashing_active_changed(self._machine.is_active)
        self._sync_controls()

    def _handle_op_finished(self, seq: int, outcome: FlashSessionOutcome) -> None:
        if self._closed:
            return
        try:
            self._last_outcome = outcome
            self._current_state = outcome.state
            self.state_label.setText(f"State: {outcome.state.upper()}")
            if outcome.preflight is not None:
                if (
                    outcome.preflight.ecu_identity is not None
                    or outcome.preflight.battery_voltage is not None
                ):
                    self._refresh_ecu_status_badges(
                        outcome.preflight.ecu_identity,
                        outcome.preflight.battery_voltage,
                    )
                    self._run_local_image_audit()
                for chk in outcome.preflight.checks:
                    if chk.code == "rom_supersession":
                        status_tag = "OK" if chk.passed else "BLOCKED"
                        self._append_log(f"Supersession [{status_tag}]: {chk.detail}")
            if outcome.operation == "read" and outcome.ok and outcome.rom_bytes is not None:
                self._last_read_bytes = outcome.rom_bytes
                self._last_read_path = outcome.backup_path
                self._reference_image = outcome.rom_bytes
                self._ecu_baseline_bytes = outcome.rom_bytes
            if outcome.operation == "compare" and outcome.compare_report is not None:
                if outcome.ok and outcome.rom_bytes is not None:
                    self._reference_image = outcome.rom_bytes
                    self._ecu_baseline_bytes = outcome.rom_bytes
                self._log_compare_report(outcome.compare_report)
            if outcome.operation in ("write", "recovery"):
                written_img = self._active_write_image
                self._active_write_image = None
                if outcome.ok:
                    if outcome.rom_bytes is not None:
                        self._reference_image = outcome.rom_bytes
                        self._ecu_baseline_bytes = outcome.rom_bytes
                    elif outcome.preflight is not None and outcome.preflight.supersession is not None:
                        self._reference_image = None
                        self._ecu_baseline_bytes = None
                    elif written_img is not None:
                        self._reference_image = written_img
                        self._ecu_baseline_bytes = written_img
            if outcome.ok:
                dashboard_log.logger().info(
                    "flasher %s complete (state=%s)",
                    outcome.operation,
                    outcome.state,
                )
            elif outcome.error:
                dashboard_log.logger().error(
                    "flasher %s failed: %s",
                    outcome.operation,
                    outcome.error,
                )
                self._append_log(f"{outcome.operation.upper()} failed: {outcome.error}")
                if outcome.ecu_corrupted_possible:
                    self._append_log(
                        "CRITICAL: Flash erase/write was interrupted. "
                        "Do not turn off ignition; run Recover ECU with a full stock ROM image."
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

    # ------------------------------------------------------------------
    # Confirmation dialog builder
    # ------------------------------------------------------------------

    def _best_reference_for_target(self) -> bytes | None:
        if not self._target_image:
            return None
        for cand in (self._ecu_baseline_bytes, self._reference_image, self._last_read_bytes):
            if cand is not None and len(cand) == len(self._target_image):
                return cand
        return None

    def build_confirm_dialog(
        self,
        operation: FlashOperation,
        *,
        image: bytes | None = None,
        label: str = "",
    ) -> FlashConfirmDialog:
        """Build the explicit Write / Recover confirmation dialog (also testable headlessly)."""
        payload = bytes(image) if image is not None else self._target_image
        eff_label = label or self._target_label or f"ROM ({_format_size(len(payload))})"
        sha8 = hashlib.sha256(payload).hexdigest()[:8].upper() if payload else "--------"

        ident = self._last_identity
        if ident is None:
            ecu_summary = "Not probed yet (will identify before erasing)"
        elif ident.in_bootloader:
            size_p = f" · {_format_size(ident.rom_size)}" if ident.rom_size > 0 else ""
            mcu_p = f" · {ident.mcu}" if ident.mcu else ""
            ecu_summary = f"LOW-ROM Bootloader{mcu_p}{size_p}"
        else:
            size_p = f" · {_format_size(ident.rom_size)}" if ident.rom_size > 0 else ""
            mcu_p = f" · {ident.mcu}" if ident.mcu else ""
            ecu_summary = f"{ident.display_id}{mcu_p}{size_p}"

        warnings: list[str] = []
        blockers: list[str] = []

        if not self._last_size_ok and self._last_size_blocker:
            blockers.append(self._last_size_blocker)
        if not self._last_checksum_valid:
            blockers.append(
                f"{self._last_checksum_text}. Recalculate checksums before flashing."
            )
        allow_sup_checked = bool(self.allow_supersession_checkbox.isChecked())
        if operation == "write":
            if allow_sup_checked:
                if ident is None:
                    blockers.append(
                        "Run 'Identify ECU' before approving a declared ROM supersession."
                    )
                elif ident.in_bootloader:
                    blockers.append(
                        "ECU is in low-ROM bootloader mode; ROM supersession requires normal ECU identity."
                    )
                elif self._active_supersession is None:
                    blockers.append(
                        "No declared ROM supersession matches the identified ECU and target image."
                    )
            elif self._last_rom_id_mismatch:
                if self._detected_supersession is not None:
                    blockers.append(
                        f"ECU ROM ID does not match target image. Enable 'Allow declared ROM supersession' "
                        f"to authorize {self._detected_supersession.source} -> {self._detected_supersession.target}."
                    )
                else:
                    blockers.append(
                        f"ECU ROM ID does not match target image ({self._last_rom_id_warning})."
                    )
        if self._last_rom_id_warning and operation == "write":
            warnings.append(self._last_rom_id_warning)
        if self._last_voltage is not None and self._last_voltage < _VBAT_WARN_THRESHOLD_V:
            warnings.append(
                f"Battery voltage is {self._last_voltage:.2f} V (below {_VBAT_WARN_THRESHOLD_V:.1f} V). "
                "Ensure a stable power supply."
            )
        if self._target_dirty and operation == "write":
            warnings.append("Target ROM has unsaved edits in ROM Editor.")
        if self._target_mirror_mismatches > 0 and operation == "write":
            warnings.append(
                f"Target ROM has {self._target_mirror_mismatches} mirrored map mismatch(es)."
            )

        write_mode_options: list[tuple[str, str]] | None = None
        write_mode_note = ""
        if operation == "write":
            prov = self.selected_provider()
            caps = provider_capabilities(prov) if prov is not None else None
            prot_prefix = max(0, int(caps.protected_prefix_bytes)) if caps is not None else 0
            prot_label = (caps.protected_region_label or "").strip() if caps is not None else ""
            cal_range = caps.cal_region_range if caps is not None else None
            full_label = (
                f"Full flash (0x{prot_prefix:X}..end)"
                if prot_prefix > 0
                else "Full flash"
            )
            ref = self._best_reference_for_target()
            if self.allow_supersession_checkbox.isChecked():
                write_mode_options = [
                    (full_label, "full"),
                ]
                write_mode_note = (
                    "Declared ROM supersession requires full flash write, automatic "
                    "readback backup, and pre-erase bootloader SHA-256 verification."
                )
            elif ref is not None and caps is not None and caps.supports_block_write:
                cmp = compare_rom_images(ref, payload, block_size=caps.block_size or 0x1000)
                if cal_range is not None and len(cal_range) == 2 and cal_range[1] > cal_range[0]:
                    cal_start, cal_end = int(cal_range[0]), int(cal_range[1])
                    cal_str = f"0x{cal_start:X}..0x{cal_end - 1:X}"
                    if cmp.identical:
                        write_mode_options = [
                            (full_label, "full"),
                            (f"Calibrations only ({cal_str})", "block_ref"),
                        ]
                        write_mode_note = "Image is byte-identical to baseline ROM."
                    else:
                        outside_cal = any(
                            r.offset < cal_start or (r.offset + r.length) > cal_end
                            for r in cmp.diff_regions
                        )
                        if not outside_cal and not self._last_rom_id_warning:
                            write_mode_options = [
                                (f"Calibrations only ({cal_str}, fast)", "block_ref"),
                                (full_label, "full"),
                            ]
                            write_mode_note = (
                                f"{cmp.differing_bytes} B changed in calibration area ({cal_str})."
                            )
                        else:
                            write_mode_options = [
                                (full_label, "full"),
                            ]
                            write_mode_note = (
                                f"{cmp.differing_bytes} B changed outside calibration area "
                                f"({cal_str}); full flash required."
                            )
                elif cmp.identical:
                    write_mode_options = [
                        (full_label, "full"),
                        ("Changed blocks only", "block_ref"),
                    ]
                    write_mode_note = "Image is byte-identical to baseline ROM."
                else:
                    write_mode_options = [
                        (f"Changed blocks only ({len(cmp.differing_blocks)} block(s))", "block_ref"),
                        (full_label, "full"),
                    ]
                    write_mode_note = (
                        f"{cmp.differing_bytes} B changed across {len(cmp.differing_blocks)} block(s)."
                    )
            else:
                write_mode_options = [
                    (full_label, "full"),
                ]
                if prot_prefix > 0:
                    prot_note = f" ({prot_label} protected)" if prot_label else ""
                    if cal_range is not None:
                        write_mode_note = (
                            f"Writes full flash (0x{prot_prefix:X}..end{prot_note}). "
                            "Open via ROM Editor or Read ROM first to enable fast calibration-only diff write."
                        )
                    else:
                        write_mode_note = f"Writes full flash (0x{prot_prefix:X}..end{prot_note})."
                else:
                    write_mode_note = "Writes full flash image."

        return FlashConfirmDialog(
            operation=operation,
            ecu_summary=ecu_summary,
            rom_label=eff_label,
            rom_size=len(payload),
            rom_sha8=sha8,
            vbat=self._last_voltage,
            checksum_text=self._last_checksum_text,
            checksum_valid=self._last_checksum_valid,
            can_recalculate_checksums=self._can_recalculate_checksums(),
            on_recalculate_checksums=self.recalculate_target_checksums,
            write_mode_options=write_mode_options,
            write_mode_note=write_mode_note,
            warnings=warnings,
            blockers=blockers,
            supersession_detail=(
                self._supersession_detail
                if operation == "write" and self.allow_supersession_checkbox.isChecked()
                else ""
            ),
            parent=self,
        )

    # ------------------------------------------------------------------
    # Operations: Identify, Read, Read EEPROM, Verify, Compare, Write, Recover
    # ------------------------------------------------------------------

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

        self._begin_worker(operation="read", target_fn=_work)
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

        self._begin_worker(operation="verify", target_fn=_work)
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

        self._begin_worker(operation="compare", target_fn=_work)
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

    def start_write(
        self,
        *,
        confirmed: bool = True,
        mode: FlashWriteMode = "block",
        reference_image: bytes | None = None,
        policy: FlashPolicy | None = None,
    ) -> bool:
        prov, err = self._preflight_guard_check("write")
        if prov is None or err:
            return False
        if not confirmed:
            msg = "WRITE blocked: explicit operator confirmation required."
            self._last_start_error = msg
            self._append_log(msg)
            return False
        payload = self._target_image
        defn = self._rom_definition
        eff_policy = policy if policy is not None else self.current_policy(operation="write")
        confirm_token = ""
        if eff_policy.allow_declared_supersession and eff_policy.require_confirmation_token and not eff_policy.dry_run:
            if self._last_identity is None:
                msg = "WRITE blocked: run 'Identify ECU' before starting a declared ROM supersession."
                self._last_start_error = msg
                self._append_log(msg)
                return False
            if self._last_identity.in_bootloader:
                msg = "WRITE blocked: ECU is in low-ROM bootloader mode; ROM supersession requires normal ECU identity."
                self._last_start_error = msg
                self._append_log(msg)
                return False
            if self._active_supersession is None:
                msg = "WRITE blocked: no declared ROM supersession matches the identified ECU and target image."
                self._last_start_error = msg
                self._append_log(msg)
                return False
            confirm_token = expected_confirmation_token(
                self._last_identity.display_id,
                hashlib.sha256(payload).hexdigest(),
                operation="write",
                supersession_pair=(
                    self._active_supersession.source,
                    self._active_supersession.target,
                ),
            )
        self._active_write_image = None if eff_policy.dry_run else payload
        cs_verifier = self._checksum_verifier
        sup_map = self._supersessions or None
        tid, channel = self._snapshot_transport_selection()
        dashboard_log.logger().info(
            "flasher write start (provider=%s, mode=%s, dry_run=%s, size=%d)",
            prov.provider_id,
            mode,
            eff_policy.dry_run,
            len(payload),
        )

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
                    policy=eff_policy,
                    confirmed=True,
                    confirm_token=confirm_token,
                    mode=mode,
                    checksum_verifier=cs_verifier,
                    ecu_identity=None,
                    reference_image=reference_image,
                    supersessions=sup_map,
                    on_progress=self._on_progress_threadsafe,
                )
            except Exception as exc:
                return FlashSessionOutcome(
                    ok=False, operation="write", state="error", error=str(exc)
                )
            finally:
                self._close_connection(conn, owns)

        self._begin_worker(operation="write", target_fn=_work)
        return True

    def run_write(
        self,
        *,
        confirmed: bool = True,
        mode: FlashWriteMode = "block",
        reference_image: bytes | None = None,
        policy: FlashPolicy | None = None,
    ) -> FlashSessionOutcome:
        if not self.start_write(
            confirmed=confirmed,
            mode=mode,
            reference_image=reference_image,
            policy=policy,
        ):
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
        confirmed: bool = True,
        policy: FlashPolicy | None = None,
    ) -> bool:
        prov, err = self._preflight_guard_check("recovery")
        if prov is None or err:
            return False
        if not confirmed:
            msg = "RECOVERY blocked: explicit operator confirmation required."
            self._last_start_error = msg
            self._append_log(msg)
            return False
        if backup_image is not None:
            payload = bytes(backup_image)
            if rom_definition is not _UNSET:
                defn = rom_definition
            elif self._rom_definition_resolver is not None:
                defn = self._safe_resolve_definition(payload)
            else:
                defn = self._rom_definition
        elif self._target_image:
            payload = self._target_image
            defn = self._rom_definition if rom_definition is _UNSET else rom_definition
        else:
            msg = "RECOVERY blocked: no ROM image selected."
            self._last_start_error = msg
            self._append_log(msg)
            return False

        eff_policy = policy if policy is not None else self.current_policy(operation="recovery")
        self._active_write_image = None if eff_policy.dry_run else payload
        cs_verifier = self._checksum_verifier
        tid, channel = self._snapshot_transport_selection()
        dashboard_log.logger().info(
            "flasher recovery start (provider=%s, dry_run=%s, size=%d)",
            prov.provider_id,
            eff_policy.dry_run,
            len(payload),
        )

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
                    policy=eff_policy,
                    confirmed=True,
                    confirm_token="",
                    checksum_verifier=cs_verifier,
                    ecu_identity=None,
                    on_progress=self._on_progress_threadsafe,
                )
            except Exception as exc:
                return FlashSessionOutcome(
                    ok=False, operation="recovery", state="error", error=str(exc)
                )
            finally:
                self._close_connection(conn, owns)

        self._begin_worker(operation="recovery", target_fn=_work)
        return True

    def run_recovery(
        self,
        backup_image: bytes | None = None,
        *,
        rom_definition: RomDefinition | None | Any = _UNSET,
        confirmed: bool = True,
        policy: FlashPolicy | None = None,
    ) -> FlashSessionOutcome:
        if not self.start_recovery(
            backup_image=backup_image,
            rom_definition=rom_definition,
            confirmed=confirmed,
            policy=policy,
        ):
            return FlashSessionOutcome(
                ok=False,
                operation="recovery",
                state="error",
                error=self._last_start_error or "recovery could not be started",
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
        if self._cancel_event is not None:
            self._cancel_event.set()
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
                    f", VBAT {ident.battery_voltage:.2f} V"
                    if ident.battery_voltage is not None
                    else ""
                )
                size_str = f", {_format_size(ident.rom_size)}" if ident.rom_size > 0 else ""
                boot_str = " [LOW-ROM BOOTLOADER]" if ident.in_bootloader else ""
                visible_extras = [
                    f"{k}={v}"
                    for k, v in (ident.extra or {}).items()
                    if k in ("cal_id", "hw_id") and v
                ]
                if ident.extra and ident.extra.get("summary"):
                    visible_extras.append(ident.extra["summary"])
                ext_str = f" · {', '.join(visible_extras)}" if visible_extras else ""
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
            if err and err.startswith("ABORTED:"):
                self._current_state = "aborted"
                self.state_label.setText("State: ABORTED")
                self._append_log(f"Read EEPROM aborted: {err.removeprefix('ABORTED:').strip()}")
            elif err or data is None:
                self._current_state = "error"
                self.state_label.setText("State: ERROR")
                self._append_log(f"Read EEPROM failed: {err or 'no data returned'}")
            else:
                self.progress_bar.setValue(100)
                self._current_state = "complete"
                self.state_label.setText("State: COMPLETE")
                sha = hashlib.sha256(data).hexdigest()
                crc = crc16_ccitt_reflected(data)
                self._append_log(
                    f"EEPROM read complete: {_format_size(len(data))} saved to {out_path_str} "
                    f"(SHA-256: {sha[:12]}, CRC-16: 0x{crc:04X})"
                )
        finally:
            self._finish_worker_common(seq, data)

    def _handle_eeprom_write_finished(
        self, seq: int, result: FlashResult | None, err: str
    ) -> None:
        if self._closed:
            return
        try:
            if err and err.startswith("ABORTED:"):
                self._current_state = "aborted"
                self.state_label.setText("State: ABORTED")
                self._append_log(f"Write EEPROM aborted: {err.removeprefix('ABORTED:').strip()}")
                dashboard_log.logger().warning("flasher write_eeprom aborted")
            elif err or result is None or not result.ok:
                self._current_state = "error"
                self.state_label.setText("State: ERROR")
                detail = err or (result.detail if result is not None else "unknown EEPROM write error")
                self._append_log(f"Write EEPROM failed: {detail}")
                dashboard_log.logger().error("flasher write_eeprom failed: %s", detail)
            else:
                self.progress_bar.setValue(100)
                self._current_state = "complete"
                self.state_label.setText("State: COMPLETE")
                self._append_log(result.detail or "Write EEPROM complete.")
                dashboard_log.logger().info("flasher write_eeprom complete")
        finally:
            self._finish_worker_common(seq, result)

    def _handle_reboot_finished(
        self, seq: int, result: FlashResult | None, err: str
    ) -> None:
        if self._closed:
            return
        try:
            if err or result is None or not result.ok:
                self._current_state = "error"
                self.state_label.setText("State: ERROR")
                detail = err or (result.detail if result is not None else "unknown reboot error")
                self._append_log(f"Reboot ECU failed: {detail}")
                dashboard_log.logger().error("flasher reboot_ecu failed: %s", detail)
            else:
                self.progress_bar.setValue(100)
                self._current_state = "complete"
                self.state_label.setText("State: COMPLETE")
                if "into application" in (result.detail or "").lower():
                    self.ecu_boot_badge.setVisible(False)
                self._append_log(result.detail or "ECU reboot complete.")
                dashboard_log.logger().info("flasher reboot_ecu complete")
        finally:
            self._finish_worker_common(seq, result)

    def build_eeprom_write_confirm_dialog(
        self,
        image: bytes | bytearray,
        *,
        label: str = "",
        default_backup_path: Path | None = None,
    ) -> EepromWriteConfirmDialog:
        """Build the explicit Write EEPROM confirmation dialog (also testable headlessly)."""
        payload = bytes(image)
        sha8 = hashlib.sha256(payload).hexdigest()[:8].upper() if payload else "--------"
        crc = crc16_ccitt_reflected(payload) if payload else 0
        eff_label = label or f"EEPROM ({_format_size(len(payload))})"

        ident = self._last_identity
        if ident is None:
            ecu_summary = "Not probed yet (will identify before writing)"
        elif ident.in_bootloader:
            mcu_p = f" · {ident.mcu}" if ident.mcu else ""
            ecu_summary = f"LOW-ROM Bootloader{mcu_p}"
        else:
            mcu_p = f" · {ident.mcu}" if ident.mcu else ""
            ecu_summary = f"{ident.display_id}{mcu_p}"

        warnings: list[str] = []
        if self._last_voltage is not None and self._last_voltage < _VBAT_WARN_THRESHOLD_V:
            warnings.append(
                f"Battery voltage is {self._last_voltage:.2f} V (below {_VBAT_WARN_THRESHOLD_V:.1f} V). "
                "Ensure a stable power supply."
            )

        if default_backup_path is None:
            base_dir = Path(self._get_dir("rom")) if self._get_dir is not None and self._get_dir("rom") else Path.cwd()
            prefix = (
                ident.display_id
                if ident is not None and ident.display_id
                else "ecu"
            )
            stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            default_backup_path = base_dir / f"{prefix}_eeprom_backup_{stamp}.bin"

        prov = self.selected_provider()
        caps = provider_capabilities(prov) if prov is not None else None
        return EepromWriteConfirmDialog(
            ecu_summary=ecu_summary,
            image_label=eff_label,
            image_size=len(payload),
            image_sha8=sha8,
            image_crc16=crc,
            default_backup_path=default_backup_path,
            vbat=self._last_voltage,
            warnings=warnings,
            expected_eeprom_size=int(caps.eeprom_size) if caps is not None else 0,
            eeprom_description=(caps.eeprom_description if caps is not None else ""),
            supports_reboot=bool(caps.supports_reboot) if caps is not None else True,
            parent=self,
        )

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

        th = threading.Thread(target=_runner, name=f"nulz-flash-id-{seq}", daemon=True)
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
        cancel_evt = threading.Event()
        self._cancel_event = cancel_evt
        self._operation_active = True
        self._pending_op_seq = seq
        self._pending_result = None
        self._pending_done = False
        self._op_started_at = time.monotonic()
        self._current_state = "reading"
        self.state_label.setText("State: READING EEPROM")
        self.progress_bar.setFormat("%p%")
        self.progress_bar.setValue(0)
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
            conn = None
            owns = False
            data: bytes | None = None
            err_msg = ""
            try:
                conn, owns = self._open_connection(prov, transport_id=tid, channel=channel)
                try:
                    params = inspect.signature(read_eeprom_fn).parameters
                except (TypeError, ValueError):
                    params = {}
                kwargs: dict[str, Any] = {}
                if "on_status" in params:
                    kwargs["on_status"] = lambda d, t, m: self._on_progress_threadsafe(
                        FlashProgress(state="reading", bytes_done=d, bytes_total=t, message=m)
                    )
                else:
                    kwargs["on_progress"] = lambda d, t: self._on_progress_threadsafe(
                        FlashProgress(state="reading", bytes_done=d, bytes_total=t)
                    )
                if "cancel_check" in params:
                    kwargs["cancel_check"] = cancel_evt.is_set
                data = bytes(read_eeprom_fn(conn, **kwargs))
                save_atomic_backup(data, out_path, overwrite=True)
            except FlashAbortedError as exc:
                err_msg = f"ABORTED: {exc}"
                data = None
            except Exception as exc:
                if cancel_evt.is_set() or type(exc).__name__.endswith("CancelledError"):
                    err_msg = f"ABORTED: {exc}"
                else:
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

        th = threading.Thread(target=_runner, name=f"nulz-flash-eep-{seq}", daemon=True)
        self._worker_thread = th
        th.start()
        return True

    def run_read_eeprom(self, output_path: Path | str) -> bytes | None:
        if not self.start_read_eeprom(output_path):
            return None
        res = self.wait_for_operation()
        return res if isinstance(res, bytes) else None

    def start_write_eeprom(
        self,
        image: bytes | bytearray,
        *,
        backup_path: Path | str,
        only_changed_pages: bool = True,
        auto_reboot: bool = False,
        confirmed: bool = True,
    ) -> bool:
        prov, err = self._preflight_guard_check("write")
        if prov is None or err:
            return False
        if not confirmed:
            msg = "WRITE EEPROM blocked: explicit operator confirmation required."
            self._last_start_error = msg
            self._append_log(msg)
            return False
        write_eeprom_fn = getattr(prov, "write_eeprom", None)
        if not callable(write_eeprom_fn):
            msg = f"Provider {prov.provider_id!r} does not support Serial EEPROM write."
            self._last_start_error = msg
            self._append_log(msg)
            return False
        payload = bytes(image)
        caps = provider_capabilities(prov)
        expected_eep_size = max(0, int(caps.eeprom_size))
        if not payload:
            msg = "WRITE EEPROM blocked: image is empty."
            self._last_start_error = msg
            self._append_log(msg)
            return False
        if expected_eep_size > 0 and len(payload) != expected_eep_size:
            msg = (
                f"WRITE EEPROM blocked: image must be {expected_eep_size} bytes "
                f"({_format_size(expected_eep_size)}), got {len(payload)}."
            )
            self._last_start_error = msg
            self._append_log(msg)
            return False
        bkp_path = Path(backup_path)
        if bkp_path.exists() or bkp_path.is_symlink():
            msg = f"WRITE EEPROM blocked: backup path already exists ({bkp_path})."
            self._last_start_error = msg
            self._append_log(msg)
            return False

        tid, channel = self._snapshot_transport_selection()
        self._op_seq += 1
        seq = self._op_seq
        cancel_evt = threading.Event()
        self._cancel_event = cancel_evt
        self._operation_active = True
        self._pending_op_seq = seq
        self._pending_result = None
        self._pending_done = False
        self._op_started_at = time.monotonic()
        self._current_state = "preflight"
        self.state_label.setText("State: PREFLIGHT")
        self.progress_bar.setFormat("%p%")
        self.progress_bar.setValue(0)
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
            conn = None
            owns = False
            result: FlashResult | None = None
            err_msg = ""
            stage_holder: list[FlashState] = ["preflight"]

            def _on_stage(stage: str) -> None:
                valid: FlashState = stage if stage in ("preflight", "backup", "writing", "verifying") else "writing"  # type: ignore[assignment]
                stage_holder[0] = valid
                self._on_machine_state_change_threadsafe(valid, True)

            def _on_status(done: int, total: int, msg: str) -> None:
                self._on_progress_threadsafe(
                    FlashProgress(state=stage_holder[0], bytes_done=done, bytes_total=total, message=msg)
                )

            try:
                conn, owns = self._open_connection(prov, transport_id=tid, channel=channel)
                try:
                    params = inspect.signature(write_eeprom_fn).parameters
                except (TypeError, ValueError):
                    params = {}
                call_kwargs: dict[str, Any] = {
                    "confirmed": True,
                    "backup_path": bkp_path,
                    "only_changed_pages": bool(only_changed_pages),
                    "on_status": _on_status,
                    "on_stage": _on_stage,
                    "cancel_check": cancel_evt.is_set,
                }
                if "auto_reboot" in params:
                    call_kwargs["auto_reboot"] = bool(auto_reboot)
                res = write_eeprom_fn(conn, payload, **call_kwargs)
                result = res if isinstance(res, FlashResult) else FlashResult(ok=bool(res), detail=str(res))
                if not result.ok and cancel_evt.is_set():
                    err_msg = f"ABORTED: {result.detail}"
            except FlashAbortedError as exc:
                err_msg = f"ABORTED: {exc}"
                result = FlashResult(ok=False, detail=str(exc))
            except Exception as exc:
                if cancel_evt.is_set() or type(exc).__name__.endswith("CancelledError"):
                    err_msg = f"ABORTED: {exc}"
                else:
                    err_msg = str(exc)
                result = FlashResult(ok=False, detail=str(exc))
            finally:
                self._close_connection(conn, owns)
                self._emit_safe(self._signals.eeprom_write_finished, seq, result, err_msg)
                with self._signal_lock:
                    self._worker_running = False
                    if self._defer_signal_delete:
                        try:
                            self._signals.worker_exited.emit()
                        except RuntimeError:
                            pass

        th = threading.Thread(target=_runner, name=f"nulz-flash-eep-wr-{seq}", daemon=True)
        self._worker_thread = th
        th.start()
        return True

    def run_write_eeprom(
        self,
        image: bytes | bytearray,
        *,
        backup_path: Path | str,
        only_changed_pages: bool = True,
        auto_reboot: bool = False,
        confirmed: bool = True,
    ) -> FlashResult:
        if not self.start_write_eeprom(
            image,
            backup_path=backup_path,
            only_changed_pages=only_changed_pages,
            auto_reboot=auto_reboot,
            confirmed=confirmed,
        ):
            return FlashResult(ok=False, detail=self._last_start_error or "EEPROM write could not be started")
        res = self.wait_for_operation()
        return res if isinstance(res, FlashResult) else FlashResult(ok=False, detail="EEPROM write timed out")

    def start_reboot_ecu(self) -> bool:
        prov, err = self._preflight_guard_check("read")
        if prov is None or err:
            return False
        reboot_fn = getattr(prov, "reboot_ecu", None)
        if not callable(reboot_fn):
            msg = f"Provider {prov.provider_id!r} does not support explicit ECU reboot."
            self._last_start_error = msg
            self._append_log(msg)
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
        self.state_label.setText("State: REBOOTING ECU")
        self.progress_bar.setFormat("%p%")
        self.progress_bar.setValue(0)
        if self._on_flashing_active_changed is not None:
            self._on_flashing_active_changed(True)
        self._sync_controls()
        with self._signal_lock:
            self._worker_running = True
        dashboard_log.logger().info("flasher reboot_ecu start (provider=%s)", prov.provider_id)

        def _runner() -> None:
            conn = None
            owns = False
            result: FlashResult | None = None
            err_msg = ""
            try:
                conn, owns = self._open_connection(prov, transport_id=tid, channel=channel)
                res = reboot_fn(conn)
                result = res if isinstance(res, FlashResult) else FlashResult(ok=bool(res), detail=str(res))
            except Exception as exc:
                err_msg = str(exc)
                result = FlashResult(ok=False, detail=err_msg)
            finally:
                self._close_connection(conn, owns)
                self._emit_safe(self._signals.reboot_finished, seq, result, err_msg)
                with self._signal_lock:
                    self._worker_running = False
                    if self._defer_signal_delete:
                        try:
                            self._signals.worker_exited.emit()
                        except RuntimeError:
                            pass

        th = threading.Thread(target=_runner, name=f"nulz-flash-reboot-{seq}", daemon=True)
        self._worker_thread = th
        th.start()
        return True

    def run_reboot_ecu(self) -> FlashResult:
        if not self.start_reboot_ecu():
            return FlashResult(ok=False, detail=self._last_start_error or "ECU reboot could not be started")
        res = self.wait_for_operation()
        return res if isinstance(res, FlashResult) else FlashResult(ok=False, detail="ECU reboot timed out")

    # ------------------------------------------------------------------
    # UI button handlers
    # ------------------------------------------------------------------

    def _on_identify_clicked(self) -> None:
        self.start_identify()

    def _on_read_clicked(self) -> None:
        if self.selected_provider() is None:
            self._append_log("Read aborted: no flasher provider selected.")
            return
        start_dir = self._get_dir("rom") if self._get_dir is not None else ""
        default_name = (
            f"{self._last_identity.display_id}_read.bin"
            if self._last_identity is not None and self._last_identity.display_id
            else "ecu_rom.bin"
        )
        initial = str(Path(start_dir) / default_name) if start_dir else default_name
        chosen, _ = QFileDialog.getSaveFileName(
            self,
            "Save ECU ROM Readback",
            initial,
            "ROM Images (*.bin);;All files (*)",
        )
        if not chosen:
            self._append_log("ROM read cancelled (no output file selected).")
            return
        out_path = Path(chosen)
        if self._remember_dir is not None:
            self._remember_dir("rom", out_path)
        self.start_read(output_path=out_path)

    def _on_read_eeprom_clicked(self) -> None:
        prov = self.selected_provider()
        if prov is None:
            self._append_log("EEPROM read aborted: no flasher provider selected.")
            return
        caps = provider_capabilities(prov)
        eep_size = max(0, int(caps.eeprom_size))
        title = (
            f"Save {_format_size(eep_size)} Serial EEPROM Dump"
            if eep_size > 0
            else "Save Serial EEPROM Dump"
        )
        start_dir = self._get_dir("rom") if self._get_dir is not None else ""
        default_name = (
            f"{self._last_identity.display_id}_eeprom.bin"
            if self._last_identity is not None and self._last_identity.display_id
            else "ecu_eeprom.bin"
        )
        initial = str(Path(start_dir) / default_name) if start_dir else default_name
        chosen, _ = QFileDialog.getSaveFileName(
            self,
            title,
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

    def _on_write_eeprom_clicked(self) -> None:
        prov = self.selected_provider()
        if prov is None:
            self._append_log("EEPROM write aborted: no flasher provider selected.")
            return
        caps = provider_capabilities(prov)
        eep_size = max(0, int(caps.eeprom_size))
        title = (
            f"Select {_format_size(eep_size)} Serial EEPROM Image to Write"
            if eep_size > 0
            else "Select Serial EEPROM Image to Write"
        )
        start_dir = self._get_dir("rom") if self._get_dir is not None else ""
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            title,
            start_dir,
            "EEPROM Images (*.bin);;All files (*)",
        )
        if not chosen:
            self._append_log("EEPROM write cancelled (no input file selected).")
            return
        in_path = Path(chosen)
        if self._remember_dir is not None:
            self._remember_dir("rom", in_path)
        try:
            data = safe_read_file_bytes(in_path, max_bytes=MAX_ROM_IMAGE_BYTES)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "EEPROM Read Error", f"Failed to read {in_path}:\n{exc}")
            return
        if not data or (eep_size > 0 and len(data) != eep_size):
            detail = (
                f"Serial EEPROM image must be exactly {eep_size} bytes ({_format_size(eep_size)}), "
                f"got {len(data)} bytes:\n{in_path}"
                if eep_size > 0
                else f"Serial EEPROM image is empty:\n{in_path}"
            )
            QMessageBox.warning(self, "Invalid EEPROM Image", detail)
            return
        ident = self._last_identity
        prefix = ident.display_id if ident is not None and ident.display_id else in_path.stem
        stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        default_bkp = in_path.parent / f"{prefix}_eeprom_backup_{stamp}.bin"
        confirm_dlg = self.build_eeprom_write_confirm_dialog(
            data,
            label=str(in_path),
            default_backup_path=default_bkp,
        )
        if confirm_dlg.exec() != QDialog.DialogCode.Accepted:
            return
        bkp = confirm_dlg.selected_backup_path()
        if bkp is None:
            return
        self.start_write_eeprom(
            data,
            backup_path=bkp,
            only_changed_pages=confirm_dlg.selected_only_changed_pages(),
            auto_reboot=confirm_dlg.selected_auto_reboot(),
            confirmed=True,
        )

    def _on_reboot_ecu_clicked(self) -> None:
        self.start_reboot_ecu()

    def _on_verify_clicked(self) -> None:
        self.start_verify()

    def _on_compare_clicked(self) -> None:
        self.start_compare()

    def _on_write_clicked(self) -> None:
        if not self._target_image:
            return
        confirm_dlg = self.build_confirm_dialog("write")
        if confirm_dlg.exec() != QDialog.DialogCode.Accepted:
            return
        choice = confirm_dlg.selected_write_choice()
        if choice == "block_ref" and not self.allow_supersession_checkbox.isChecked():
            self.start_write(
                confirmed=True,
                mode="block",
                reference_image=self._best_reference_for_target(),
            )
        else:
            self.start_write(confirmed=True, mode="full", reference_image=None)

    def _on_recover_clicked(self) -> None:
        if not self._target_image:
            self._on_browse_image()
            if not self._target_image:
                return
        confirm_dlg = self.build_confirm_dialog("recovery")
        if confirm_dlg.exec() != QDialog.DialogCode.Accepted:
            return
        self.start_recovery(backup_image=self._target_image, confirmed=True)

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
        self.set_target_image(
            data,
            rom_definition=None,
            reference_image=None,
            active_rom_session=None,
            label=str(path),
        )

    # ------------------------------------------------------------------
    # Cleanup & close guards
    # ------------------------------------------------------------------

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
                self._signals.op_finished,
                self._signals.identify_finished,
                self._signals.eeprom_finished,
                self._signals.eeprom_write_finished,
                self._signals.reboot_finished,
            ):
                try:
                    sig.disconnect()
                except (RuntimeError, TypeError):
                    pass
            if worker_alive:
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

    def closeEvent(self, event: Any) -> None:
        if not self._guard_close():
            event.ignore()
            return
        self.cleanup_signals()
        super().closeEvent(event)


__all__ = ["EepromWriteConfirmDialog", "FlashConfirmDialog", "FlashDialog"]
