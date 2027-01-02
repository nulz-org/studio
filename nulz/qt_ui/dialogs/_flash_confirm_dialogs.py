"""Confirmation dialogs, worker signals, and confirmation builders for FlashDialog."""

from __future__ import annotations

import datetime as dt
import hashlib
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QFrame,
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
from nulz.flashing.constraints import evaluate_planned_blocks_constraints
from nulz.flashing.engine import _format_size
from nulz.qt_ui.dialogs._dialog_ids import (
    attach_eeprom_confirm_ui_ids,
    attach_flash_confirm_ui_ids,
)
from nulz.qt_ui.dialogs._flash_dialog_builder import (
    ConfirmRefreshState,
    apply_confirm_refresh_state,
    build_confirm_constraint_lock,
    build_confirm_cross_flash_detail,
)
from nulz.qt_ui.dialogs._flash_dialog_builder import (
    collect_confirm_warnings_and_blockers as _collect_confirm_warnings_and_blockers,
)
from nulz.qt_ui.services import resolve_dialog_service
from nulz.qt_ui.theme import MONO_CSS, configure_form_layout

if TYPE_CHECKING:
    from collections.abc import Callable

    from PySide6.QtGui import QResizeEvent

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
        on_refresh_state: Callable[[], ConfirmRefreshState] | None = None,
        write_mode_options: list[tuple[str, str]] | None,
        write_mode_note: str,
        lock_write_mode: bool = False,
        warnings: list[str],
        blockers: list[str],
        cross_flash_detail: str = "",
        cross_flash_known: bool = False,
        rom_row_label: str = "ROM File:",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._operation = operation
        self._on_recalculate = on_recalculate_checksums
        self._on_refresh_state = on_refresh_state
        self._can_recalculate_checksums = bool(can_recalculate_checksums)
        self._blockers = list(blockers)
        self._checksum_valid = bool(checksum_valid)

        is_recovery = operation == "recovery"
        title = (
            "Confirm ECU Recovery"
            if is_recovery
            else ("Confirm Cross-Flash Write" if cross_flash_detail else "Confirm Write ROM")
        )
        self.setWindowTitle(title)
        self.setModal(True)
        self.setMinimumWidth(620)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(8)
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
                lock_write_mode=lock_write_mode,
                cross_flash_detail=cross_flash_detail,
                cross_flash_known=cross_flash_known,
                rom_row_label=rom_row_label,
            )
        )
        self._build_notices_and_buttons(root, warnings=warnings, is_recovery=is_recovery)
        self._refresh_blocker_state(blockers)
        attach_flash_confirm_ui_ids(self)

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
        lock_write_mode: bool = False,
        cross_flash_detail: str,
        cross_flash_known: bool,
        rom_row_label: str = "ROM File:",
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
        form.addRow(rom_row_label, self.rom_label)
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
        self._add_write_mode_row(
            form,
            write_mode_options=write_mode_options,
            write_mode_note=write_mode_note,
            lock_write_mode=lock_write_mode,
        )
        return form

    def _add_write_mode_row(
        self,
        form: QFormLayout,
        *,
        write_mode_options: list[tuple[str, str]] | None,
        write_mode_note: str,
        lock_write_mode: bool,
    ) -> None:
        self.mode_combo = None
        self.write_mode_note_label = None
        if write_mode_options is None or not write_mode_options:
            return
        mode_box = QVBoxLayout()
        mode_box.setSpacing(4)
        self.mode_combo = QComboBox(self)
        for title, data in write_mode_options:
            self.mode_combo.addItem(title, data)
        if lock_write_mode:
            self.mode_combo.setEnabled(False)
            if write_mode_note:
                self.mode_combo.setToolTip(write_mode_note)
        mode_box.addWidget(self.mode_combo)
        note_lbl = QLabel(write_mode_note, self)
        note_lbl.setProperty("role", "warn" if lock_write_mode else "muted")
        note_lbl.setWordWrap(True)
        note_lbl.setVisible(bool(write_mode_note))
        self.write_mode_note_label = note_lbl
        mode_box.addWidget(note_lbl)
        form.addRow("Write Mode:", mode_box)

    def _build_notices_and_buttons(
        self,
        root: QVBoxLayout,
        *,
        warnings: list[str],
        is_recovery: bool,
    ) -> None:
        sep = QFrame(self)
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setFrameShadow(QFrame.Shadow.Sunken)
        root.addWidget(sep)
        self.warnings_label = QLabel("", self)
        self.warnings_label.setStyleSheet("color: #FBBF24;")
        if warnings:
            self.warnings_label.setText("\n".join(f"Warning: {w}" for w in warnings))
        self.warnings_label.setVisible(bool(warnings))
        self.blockers_label = QLabel("", self)
        self.blockers_label.setStyleSheet("color: #F87171; font-weight: 600;")
        self._safety_note_label = QLabel(
            "Do not disconnect the adapter or turn off ignition while flashing is in progress.",
            self,
        )
        self._safety_note_label.setProperty("role", "muted")
        for lbl in (self.warnings_label, self.blockers_label, self._safety_note_label):
            lbl.setWordWrap(True)
            lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
            root.addWidget(lbl)
        root.addSpacing(4)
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

    def _sync_notice_heights(self, dialog_width: int) -> None:
        if self.write_mode_note_label is not None and not self.write_mode_note_label.isHidden():
            nw = max(200, dialog_width - 130)
            self.write_mode_note_label.setFixedHeight(
                max(14, self.write_mode_note_label.heightForWidth(nw))
            )
        content_w = max(200, dialog_width - 32)
        for lbl in (self.warnings_label, self.blockers_label, self._safety_note_label):
            if not lbl.isHidden():
                lbl.setFixedHeight(max(14, lbl.heightForWidth(content_w)))

    def _fit_compact_height(self) -> None:
        w = max(self.width(), self.minimumWidth())
        self._sync_notice_heights(w)
        if (lay := self.layout()) is not None:
            lay.activate()
            self.resize(w, max(160, lay.sizeHint().height()))

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._sync_notice_heights(event.size().width())

    def selected_write_choice(self) -> str:
        return "full" if self.mode_combo is None else str(self.mode_combo.currentData() or "full")

    def _refresh_blocker_state(self, blockers: list[str]) -> None:
        has_blockers = bool(blockers)
        self.blockers_label.setText(
            "\n".join(f"Blocked: {b}" for b in blockers) if has_blockers else ""
        )
        self.blockers_label.setVisible(has_blockers)
        self.confirm_btn.setEnabled(not has_blockers)
        self._fit_compact_height()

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
        self.recalc_btn.setVisible((not self._checksum_valid) and self._can_recalculate_checksums)
        if self._on_refresh_state is not None:
            apply_confirm_refresh_state(self, self._on_refresh_state())
        elif not self._checksum_valid:
            self._refresh_blocker_state(self._blockers)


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
            self, "Save Pre-Write EEPROM Backup", initial, "EEPROM Images (*.bin);;All files (*)"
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
        has_b = bool(blockers)
        self.blockers_label.setText("\n".join(f"Blocked: {b}" for b in blockers) if has_b else "")
        self.blockers_label.setVisible(has_b)
        self.confirm_btn.setEnabled(not has_b)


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
    wc = dlg._target_write_constraints  # noqa: SLF001
    if wc is not None and wc.cal_only_blocked_windows and cmp.differing_blocks:
        prov = dlg.selected_provider()
        eff_caps = provider_capabilities(prov) if prov is not None else None
        if eff_caps is not None:
            blocked = evaluate_planned_blocks_constraints(
                eff_caps,
                len(payload),
                cmp.differing_blocks,
                wc,
                preflight=None,
            )
            if blocked is not None:
                return ([(full_label, "full")], blocked[0])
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
    opts, note, _locked = _build_write_mode_options_with_lock(dlg, payload)
    return opts, note


def _build_write_mode_options_with_lock(
    dlg: FlashDialog,
    payload: bytes,
) -> tuple[list[tuple[str, str]], str, bool]:
    prov = dlg.selected_provider()
    caps = provider_capabilities(prov) if prov is not None else None
    prot_prefix = max(0, int(caps.protected_prefix_bytes)) if caps is not None else 0
    prot_label = (caps.protected_region_label or "").strip() if caps is not None else ""
    cal_range = caps.cal_region_range if caps is not None else None
    full_label = f"Full flash (0x{prot_prefix:X}..end)" if prot_prefix > 0 else "Full flash"
    locked = build_confirm_constraint_lock(dlg, full_label=full_label)
    if locked is not None:
        return locked
    ref = dlg._best_reference_for_target()  # noqa: SLF001
    if ref is not None and caps is not None and caps.supports_block_write:
        opts, note = _compute_diff_write_mode_options(
            dlg,
            payload,
            ref,
            full_label=full_label,
            caps=caps,
        )
        return opts, note, len(opts) == 1 and opts[0][1] == "full"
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
    return [(full_label, "full")], note, False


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
    lock_write_mode = False
    if operation == "write":
        write_mode_options, write_mode_note, lock_write_mode = _build_write_mode_options_with_lock(
            dlg, payload
        )

    cross_flash_detail = ""
    cross_flash_known = False
    if operation == "write":
        cross_flash_detail, cross_flash_known = build_confirm_cross_flash_detail(dlg)

    def _refresh_confirm_state() -> ConfirmRefreshState:
        refreshed_warnings, refreshed_blockers = _collect_confirm_warnings_and_blockers(
            dlg, operation
        )
        if operation == "write":
            refreshed_opts, refreshed_note, refreshed_lock = _build_write_mode_options_with_lock(
                dlg,
                dlg._target_image,  # noqa: SLF001
            )
            return ConfirmRefreshState(
                warnings=refreshed_warnings,
                blockers=refreshed_blockers,
                write_mode_options=refreshed_opts,
                write_mode_note=refreshed_note,
                lock_write_mode=refreshed_lock,
            )
        return ConfirmRefreshState(warnings=refreshed_warnings, blockers=refreshed_blockers)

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
        on_refresh_state=_refresh_confirm_state,
        write_mode_options=write_mode_options,
        write_mode_note=write_mode_note,
        lock_write_mode=lock_write_mode,
        warnings=warnings,
        blockers=blockers,
        cross_flash_detail=cross_flash_detail,
        cross_flash_known=cross_flash_known,
        rom_row_label="ROM Image:" if dlg._active_rom_session is not None else "ROM File:",  # noqa: SLF001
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
