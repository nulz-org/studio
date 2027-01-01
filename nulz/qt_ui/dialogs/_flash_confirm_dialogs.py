"""Confirmation dialogs, worker signals, and confirmation builders for FlashDialog."""

from __future__ import annotations

import datetime as dt
import hashlib
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from nulz.flashing import (
    FlashOperation,
    FlashState,
    compare_rom_images,
    crc16_ccitt_reflected,
    provider_capabilities,
)
from nulz.flashing.engine import _format_size
from nulz.qt_ui.dialogs._dialog_ids import (
    attach_eeprom_confirm_ui_ids,
    attach_flash_confirm_ui_ids,
)
from nulz.qt_ui.services import resolve_dialog_service
from nulz.qt_ui.theme import MONO_CSS, configure_form_layout

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.qt_ui.dialogs.flash_dialog import FlashDialog
    from nulz.qt_ui.services import DialogService

_UNSET: object = object()
_VBAT_WARN_THRESHOLD_V = 11.8
_VBAT_HARD_FLOOR_V = 10.5

_FLASH_STATE_MAP: dict[str, FlashState] = {
    "idle": "idle",
    "preflight": "preflight",
    "reading": "reading",
    "backup": "backup",
    "erasing": "erasing",
    "writing": "writing",
    "verifying": "verifying",
    "recovering": "recovering",
    "complete": "complete",
    "aborted": "aborted",
    "error": "error",
}


def coerce_flash_state(state: str, default: FlashState = "idle") -> FlashState:
    return _FLASH_STATE_MAP.get(state, default)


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

    def __init__(  # noqa: PLR0913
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
        cross_flash_detail: str = "",
        cross_flash_known: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._operation = operation
        self._on_recalculate = on_recalculate_checksums
        self._non_checksum_blockers = [b for b in blockers if "checksum" not in b.lower()]
        self._checksum_valid = bool(checksum_valid)

        is_recovery = operation == "recovery"
        if is_recovery:
            self.setWindowTitle("Confirm ECU Recovery")
        elif cross_flash_detail:
            self.setWindowTitle("Confirm Cross-Flash Write")
        else:
            self.setWindowTitle("Confirm Write ROM")
        self.setModal(True)
        self.setMinimumWidth(620)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)
        root.addLayout(
            self._build_form(
                ecu_summary=ecu_summary,
                rom_label=rom_label,
                rom_size=rom_size,
                rom_sha8=rom_sha8,
                vbat=vbat,
                checksum_text=checksum_text,
                can_recalculate_checksums=can_recalculate_checksums,
                write_mode_options=write_mode_options,
                write_mode_note=write_mode_note,
                cross_flash_detail=cross_flash_detail,
                cross_flash_known=cross_flash_known,
            )
        )
        self._build_notices_and_buttons(root, warnings=warnings, is_recovery=is_recovery)
        self._refresh_blocker_state(blockers)
        attach_flash_confirm_ui_ids(self)
        self.adjustSize()

    def _build_form(  # noqa: PLR0913
        self,
        *,
        ecu_summary: str,
        rom_label: str,
        rom_size: int,
        rom_sha8: str,
        vbat: float | None,
        checksum_text: str,
        can_recalculate_checksums: bool,
        write_mode_options: list[tuple[str, str]] | None,
        write_mode_note: str,
        cross_flash_detail: str,
        cross_flash_known: bool,
    ) -> QFormLayout:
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

        self.cross_flash_label: QLabel | None = None
        if cross_flash_detail:
            self.cross_flash_label = QLabel(cross_flash_detail, self)
            self.cross_flash_label.setWordWrap(True)
            cf_style = (
                f"font-family: {MONO_CSS};"
                if cross_flash_known
                else f"font-family: {MONO_CSS}; color: #FBBF24; font-weight: 600;"
            )
            self.cross_flash_label.setStyleSheet(cf_style)
            form.addRow("Cross-Flash:", self.cross_flash_label)

        self.mode_combo: QComboBox | None = None
        if write_mode_options is not None and write_mode_options:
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
        return form

    def _build_notices_and_buttons(
        self,
        root: QVBoxLayout,
        *,
        warnings: list[str],
        is_recovery: bool,
    ) -> None:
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

    def __init__(  # noqa: PLR0913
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
        dialogs: DialogService | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._dialogs = dialogs
        self._image_size = int(image_size)
        self._expected_eeprom_size = max(0, int(expected_eeprom_size))
        self.setWindowTitle("Confirm Write EEPROM")
        self.setModal(True)
        self.setMinimumWidth(620)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)
        root.addLayout(
            self._build_form(
                ecu_summary=ecu_summary,
                image_label=image_label,
                image_sha8=image_sha8,
                image_crc16=image_crc16,
                default_backup_path=default_backup_path,
                vbat=vbat,
                supports_reboot=supports_reboot,
            )
        )
        self._build_footer(root, warnings=warnings, eeprom_description=eeprom_description)
        self._refresh_blockers()
        attach_eeprom_confirm_ui_ids(self)
        self.adjustSize()

    def _build_form(  # noqa: PLR0913
        self,
        *,
        ecu_summary: str,
        image_label: str,
        image_sha8: str,
        image_crc16: int,
        default_backup_path: Path,
        vbat: float | None,
        supports_reboot: bool,
    ) -> QFormLayout:
        form = QFormLayout()
        configure_form_layout(form)
        form.setVerticalSpacing(8)

        self.ecu_label = QLabel(ecu_summary, self)
        self.ecu_label.setStyleSheet(f"font-family: {MONO_CSS}; font-weight: 600;")
        form.addRow("Target ECU:", self.ecu_label)

        self.image_label = QLabel(
            f"{image_label} ({_format_size(self._image_size)}, "
            f"SHA-256: {image_sha8}, CRC-16: 0x{image_crc16:04X})",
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
        self.mode_combo.addItem("Changed pages only (fast, recommended)", userData=True)
        self.mode_combo.addItem("Write all pages (force)", userData=False)
        form.addRow("Write Mode:", self.mode_combo)

        self.auto_reboot_checkbox = QCheckBox("Auto-reboot ECU after write", self)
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
        return form

    def _build_footer(
        self,
        root: QVBoxLayout,
        *,
        warnings: list[str],
        eeprom_description: str,
    ) -> None:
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

    def selected_backup_path(self) -> Path | None:
        raw = self.backup_path_edit.text().strip()
        return Path(raw) if raw else None

    def selected_only_changed_pages(self) -> bool:
        return bool(self.mode_combo.currentData())

    def selected_auto_reboot(self) -> bool:
        return bool(self.auto_reboot_checkbox.isChecked())

    def _on_browse_backup(self) -> None:
        initial = self.backup_path_edit.text().strip() or "ecu_eeprom_backup.bin"
        chosen, _ = resolve_dialog_service(self, self._dialogs).save_file(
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


def _format_ecu_summary(dlg: FlashDialog, *, include_size: bool) -> str:
    ident = dlg._last_identity  # noqa: SLF001
    if ident is None:
        return (
            "Not probed yet (will identify before erasing)"
            if include_size
            else "Not probed yet (will identify before writing)"
        )
    size_p = f" · {_format_size(ident.rom_size)}" if (include_size and ident.rom_size > 0) else ""
    mcu_p = f" · {ident.mcu}" if ident.mcu else ""
    if ident.in_bootloader:
        return f"LOW-ROM Bootloader{mcu_p}{size_p}"
    return f"{ident.display_id}{mcu_p}{size_p}"


def _collect_confirm_warnings_and_blockers(
    dlg: FlashDialog,
    operation: FlashOperation,
) -> tuple[list[str], list[str]]:
    warnings: list[str] = []
    blockers: list[str] = []
    ident = dlg._last_identity  # noqa: SLF001

    if operation == "write" and ident is not None and ident.in_bootloader:
        blockers.append("ECU is in bootloader mode; use Recover ECU instead of normal write.")
    if not dlg._last_size_ok and dlg._last_size_blocker:  # noqa: SLF001
        blockers.append(dlg._last_size_blocker)  # noqa: SLF001
    if not dlg._last_checksum_valid:  # noqa: SLF001
        blockers.append(
            f"{dlg._last_checksum_text}. Recalculate checksums before flashing."  # noqa: SLF001
        )
    if dlg._last_rom_id_warning and operation == "write":  # noqa: SLF001
        warnings.append(dlg._last_rom_id_warning)  # noqa: SLF001
    if dlg._last_voltage is not None and dlg._last_voltage < _VBAT_WARN_THRESHOLD_V:  # noqa: SLF001
        warnings.append(
            f"Battery voltage is {dlg._last_voltage:.2f} V (below {_VBAT_WARN_THRESHOLD_V:.1f} V). "  # noqa: SLF001
            "Ensure a stable power supply."
        )
    if dlg._target_dirty and operation == "write":  # noqa: SLF001
        warnings.append("Target ROM has unsaved edits in ROM Editor.")
    if dlg._target_mirror_mismatches > 0 and operation == "write":  # noqa: SLF001
        warnings.append(
            f"Target ROM has {dlg._target_mirror_mismatches} mirrored map mismatch(es)."  # noqa: SLF001
        )
    return warnings, blockers


def _compute_diff_write_mode_options(
    dlg: FlashDialog,
    payload: bytes,
    ref: bytes,
    *,
    full_label: str,
    caps: object,
) -> tuple[list[tuple[str, str]], str]:
    block_size = int(getattr(caps, "block_size", 0) or 0)
    erase_blocks = tuple(getattr(caps, "erase_blocks", ()) or ())
    prot_prefix = max(0, int(getattr(caps, "protected_prefix_bytes", 0) or 0))
    cal_range_raw = getattr(caps, "cal_region_range", None)
    cal_range = (
        (int(cal_range_raw[0]), int(cal_range_raw[1]))
        if isinstance(cal_range_raw, (tuple, list)) and len(cal_range_raw) == 2
        else None
    )
    cmp = compare_rom_images(
        ref,
        payload,
        block_size=block_size or 0x1000,
        erase_blocks=erase_blocks,
        ignore_prefix_bytes=prot_prefix,
    )
    if cal_range is not None and cal_range[1] > cal_range[0]:
        cal_start, cal_end = cal_range
        cal_str = f"0x{cal_start:X}..0x{cal_end - 1:X}"
        if cmp.identical:
            return (
                [(full_label, "full"), (f"Calibrations only ({cal_str})", "block_ref")],
                "Image is byte-identical to baseline ROM.",
            )
        outside_cal = (
            len(ref) != len(payload)
            or (
                cal_start > prot_prefix
                and ref[prot_prefix:cal_start] != payload[prot_prefix:cal_start]
            )
            or ref[max(prot_prefix, cal_end) :] != payload[max(prot_prefix, cal_end) :]
        )
        if not outside_cal and not dlg._last_rom_id_warning:  # noqa: SLF001
            return (
                [(f"Calibrations only ({cal_str}, fast)", "block_ref"), (full_label, "full")],
                f"{cmp.differing_bytes} B changed in calibration area ({cal_str}).",
            )
        note = (
            f"{cmp.differing_bytes} B changed outside calibration area "
            f"({cal_str}); full flash required."
        )
        return ([(full_label, "full")], note)
    if cmp.identical:
        return (
            [(full_label, "full"), ("Changed blocks only", "block_ref")],
            "Image is byte-identical to baseline ROM.",
        )
    return (
        [
            (f"Changed blocks only ({len(cmp.differing_blocks)} block(s))", "block_ref"),
            (full_label, "full"),
        ],
        f"{cmp.differing_bytes} B changed across {len(cmp.differing_blocks)} block(s).",
    )


def _build_write_mode_options(
    dlg: FlashDialog,
    payload: bytes,
) -> tuple[list[tuple[str, str]], str]:
    prov = dlg.selected_provider()
    caps = provider_capabilities(prov) if prov is not None else None
    prot_prefix = max(0, int(caps.protected_prefix_bytes)) if caps is not None else 0
    prot_label = (caps.protected_region_label or "").strip() if caps is not None else ""
    cal_range = caps.cal_region_range if caps is not None else None
    full_label = f"Full flash (0x{prot_prefix:X}..end)" if prot_prefix > 0 else "Full flash"
    ref = dlg._best_reference_for_target()  # noqa: SLF001
    if dlg._last_rom_id_mismatch:  # noqa: SLF001
        cf_note = (
            "ECU ROM ID differs from target image; calibration-only write is "
            "disallowed and full flash write is required."
            if dlg._last_ecu_rom_id  # noqa: SLF001
            else (
                "ECU did not report a ROM ID; calibration-only write is "
                "disallowed and full flash write is required."
            )
        )
        return ([(full_label, "full")], cf_note)
    is_superseded = (
        dlg._rom_definition is not None and dlg._rom_definition.match_kind == "superseded"  # noqa: SLF001
    ) or (
        dlg._target_resolution is not None and dlg._target_resolution.match_kind == "superseded"  # noqa: SLF001
    )
    if is_superseded:
        return (
            [(full_label, "full")],
            "Superseded ROM image requires full flash write; calibration-only write is disallowed.",
        )
    if ref is not None and caps is not None and caps.supports_block_write:
        return _compute_diff_write_mode_options(
            dlg,
            payload,
            ref,
            full_label=full_label,
            caps=caps,
        )
    if prot_prefix > 0:
        prot_note = f" ({prot_label} protected)" if prot_label else ""
        if cal_range is not None:
            note = (
                f"Writes full flash (0x{prot_prefix:X}..end{prot_note}). "
                "Open via ROM Editor or Read ROM first to enable fast calibration-only diff write."
            )
        else:
            note = f"Writes full flash (0x{prot_prefix:X}..end{prot_note})."
    else:
        note = "Writes full flash image."
    return [(full_label, "full")], note


def build_confirm_dialog(
    dlg: FlashDialog,
    operation: FlashOperation,
    *,
    image: bytes | None = None,
    label: str = "",
) -> FlashConfirmDialog:
    payload = bytes(image) if image is not None else dlg._target_image  # noqa: SLF001
    eff_label = label or dlg._target_label or f"ROM ({_format_size(len(payload))})"  # noqa: SLF001
    sha8 = hashlib.sha256(payload).hexdigest()[:8].upper() if payload else "--------"
    ecu_summary = _format_ecu_summary(dlg, include_size=True)
    warnings, blockers = _collect_confirm_warnings_and_blockers(dlg, operation)
    write_mode_options: list[tuple[str, str]] | None = None
    write_mode_note = ""
    if operation == "write":
        write_mode_options, write_mode_note = _build_write_mode_options(dlg, payload)

    cross_flash_detail = ""
    cross_flash_known = False
    if operation == "write" and dlg._last_rom_id_mismatch:  # noqa: SLF001
        ecu_tag = dlg._last_ecu_rom_id  # noqa: SLF001
        target_tag = dlg._last_target_rom_id  # noqa: SLF001
        if not ecu_tag:
            cross_flash_detail = (
                f"unknown ECU -> {target_tag} (ECU did not report a ROM/ECU identifier)"
            )
        elif dlg._detected_supersession is not None:  # noqa: SLF001
            cross_flash_detail = f"{ecu_tag} -> {target_tag}\n{dlg._supersession_detail}"  # noqa: SLF001
            cross_flash_known = True
        else:
            cross_flash_detail = f"{ecu_tag} -> {target_tag} (not listed in compatibility catalog)"

    return FlashConfirmDialog(
        operation=operation,
        ecu_summary=ecu_summary,
        rom_label=eff_label,
        rom_size=len(payload),
        rom_sha8=sha8,
        vbat=dlg._last_voltage,  # noqa: SLF001
        checksum_text=dlg._last_checksum_text,  # noqa: SLF001
        checksum_valid=dlg._last_checksum_valid,  # noqa: SLF001
        can_recalculate_checksums=dlg._can_recalculate_checksums(),  # noqa: SLF001
        on_recalculate_checksums=dlg.recalculate_target_checksums,
        write_mode_options=write_mode_options,
        write_mode_note=write_mode_note,
        warnings=warnings,
        blockers=blockers,
        cross_flash_detail=cross_flash_detail,
        cross_flash_known=cross_flash_known,
        parent=dlg,
    )


def build_eeprom_write_confirm_dialog(
    dlg: FlashDialog,
    image: bytes | bytearray,
    *,
    label: str = "",
    default_backup_path: Path | None = None,
) -> EepromWriteConfirmDialog:
    payload = bytes(image)
    sha8 = hashlib.sha256(payload).hexdigest()[:8].upper() if payload else "--------"
    crc = crc16_ccitt_reflected(payload) if payload else 0
    eff_label = label or f"EEPROM ({_format_size(len(payload))})"
    ecu_summary = _format_ecu_summary(dlg, include_size=False)

    warnings: list[str] = []
    if dlg._last_voltage is not None and dlg._last_voltage < _VBAT_WARN_THRESHOLD_V:  # noqa: SLF001
        warnings.append(
            f"Battery voltage is {dlg._last_voltage:.2f} V (below {_VBAT_WARN_THRESHOLD_V:.1f} V). "  # noqa: SLF001
            "Ensure a stable power supply."
        )

    if default_backup_path is None:
        rom_dir = dlg._get_dir("rom") if dlg._get_dir is not None else ""  # noqa: SLF001
        base_dir = Path(rom_dir) if rom_dir else Path.cwd()
        ident = dlg._last_identity  # noqa: SLF001
        prefix = ident.display_id if ident is not None and ident.display_id else "ecu"
        stamp = dt.datetime.now(tz=dt.UTC).astimezone().strftime("%Y%m%d-%H%M%S")
        default_backup_path = base_dir / f"{prefix}_eeprom_backup_{stamp}.bin"

    prov = dlg.selected_provider()
    caps = provider_capabilities(prov) if prov is not None else None
    return EepromWriteConfirmDialog(
        ecu_summary=ecu_summary,
        image_label=eff_label,
        image_size=len(payload),
        image_sha8=sha8,
        image_crc16=crc,
        default_backup_path=default_backup_path,
        vbat=dlg._last_voltage,  # noqa: SLF001
        warnings=warnings,
        expected_eeprom_size=int(caps.eeprom_size) if caps is not None else 0,
        eeprom_description=(caps.eeprom_description if caps is not None else ""),
        supports_reboot=bool(caps.supports_reboot) if caps is not None else True,
        dialogs=getattr(dlg, "_dialogs", None),
        parent=dlg,
    )
