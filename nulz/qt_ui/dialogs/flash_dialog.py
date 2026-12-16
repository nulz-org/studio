"""Fail-closed ECU Flasher dialog integrating ``FlashStateMachine`` and ``FlashProvider`` plugins."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.flashing import (
    FlashOperation,
    FlashPolicy,
    FlashPreflightReport,
    FlashProgress,
    FlashSessionOutcome,
    FlashState,
    FlashStateMachine,
    FlashWriteMode,
    provider_capabilities,
)
from tools.can_dashboard.plugins.api import FlashProvider, FlashRegistry
from tools.can_dashboard.rom.checksums import ChecksumRegistry
from tools.can_dashboard.rom.defs import RomDefinition


class FlashDialog(QDialog):
    """Unified fail-closed Read / Verify / Compare / Write / Recovery workflow dialog."""

    def __init__(
        self,
        flash_registry: FlashRegistry,
        *,
        checksum_registry: ChecksumRegistry | None = None,
        connection_factory: Callable[[FlashProvider], Any] | None = None,
        active_rom_bytes: bytes | None = None,
        active_rom_definition: RomDefinition | None = None,
        active_rom_label: str = "",
        backup_dir: Path | str | None = None,
        on_flashing_active_changed: Callable[[bool], None] | None = None,
        on_rom_read: Callable[[bytes, Path | None], None] | None = None,
        get_dir: Callable[[str], str] | None = None,
        remember_dir: Callable[[str, str | Path], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._registry = flash_registry
        self._connection_factory = connection_factory
        self._on_flashing_active_changed = on_flashing_active_changed
        self._on_rom_read = on_rom_read
        self._get_dir = get_dir
        self._remember_dir = remember_dir

        self._target_image: bytes = bytes(active_rom_bytes) if active_rom_bytes else b""
        self._rom_definition: RomDefinition | None = active_rom_definition
        self._target_label: str = active_rom_label
        self._last_backup_path: Path | None = None
        self._last_backup_bytes: bytes | None = None
        self._last_read_bytes: bytes | None = None
        self._last_preflight: FlashPreflightReport | None = None
        self._checksum_verifier: Callable[[bytes], Any] | None = None

        self._machine = FlashStateMachine(
            checksum_registry=checksum_registry,
            on_state_change=self._on_machine_state_change,
        )

        self.setWindowTitle("ECU Flasher (Fail-Closed)")
        self.resize(840, 660)

        root = QVBoxLayout(self)
        root.setSpacing(10)

        # 1. Provider & ROM image selection
        top_box = QGroupBox("Target & Flasher Backend", self)
        top_form = QFormLayout(top_box)

        self.provider_combo = QComboBox(top_box)
        self.provider_combo.currentIndexChanged.connect(self._on_provider_changed)
        top_form.addRow("Flasher Provider:", self.provider_combo)

        self.provider_info_label = QLabel("", top_box)
        self.provider_info_label.setWordWrap(True)
        top_form.addRow("Capabilities:", self.provider_info_label)

        img_row = QHBoxLayout()
        self.image_path_edit = QLineEdit(top_box)
        self.image_path_edit.setReadOnly(True)
        self.image_path_edit.setPlaceholderText("Select a .bin ROM image or open one in ROM Editor")
        self.browse_image_btn = QPushButton("Browse ROM...", top_box)
        self.browse_image_btn.clicked.connect(self._on_browse_image)
        img_row.addWidget(self.image_path_edit, 1)
        img_row.addWidget(self.browse_image_btn)
        top_form.addRow("Target Image:", img_row)

        bkp_row = QHBoxLayout()
        self.backup_dir_edit = QLineEdit(top_box)
        self.backup_dir_edit.setText(str(Path(backup_dir)) if backup_dir is not None else "")
        self.backup_dir_edit.setPlaceholderText("Directory for mandatory automatic readback backups")
        self.browse_backup_btn = QPushButton("Browse...", top_box)
        self.browse_backup_btn.clicked.connect(self._on_browse_backup_dir)
        bkp_row.addWidget(self.backup_dir_edit, 1)
        bkp_row.addWidget(self.browse_backup_btn)
        top_form.addRow("Backup Folder:", bkp_row)

        root.addWidget(top_box)

        # 2. Fail-closed safety controls
        safety_box = QGroupBox("Safety Gates (Fail-Closed Defaults)", self)
        safety_layout = QVBoxLayout(safety_box)

        toggles_row = QHBoxLayout()
        self.read_only_checkbox = QCheckBox("Read-Only Mode (Blocks Writes)", safety_box)
        self.read_only_checkbox.setChecked(True)
        self.dry_run_checkbox = QCheckBox("Dry-Run / Simulate", safety_box)
        self.dry_run_checkbox.setChecked(True)
        self.auto_backup_checkbox = QCheckBox("Automatic Readback Backup", safety_box)
        self.auto_backup_checkbox.setChecked(True)
        self.write_mode_combo = QComboBox(safety_box)
        self.write_mode_combo.addItem("Block Write (Changed Blocks)", "block")
        self.write_mode_combo.addItem("Full Write (All Blocks)", "full")
        toggles_row.addWidget(self.read_only_checkbox)
        toggles_row.addWidget(self.dry_run_checkbox)
        toggles_row.addWidget(self.auto_backup_checkbox)
        toggles_row.addWidget(self.write_mode_combo)
        safety_layout.addLayout(toggles_row)

        confirm_row = QHBoxLayout()
        self.confirm_checkbox = QCheckBox(
            "Operator confirms stable battery (>= 12 V), ignition ON, engine OFF",
            safety_box,
        )
        self.confirm_checkbox.setChecked(False)
        self.confirm_token_edit = QLineEdit(safety_box)
        self.confirm_token_edit.setPlaceholderText("Confirmation token (shown by Preflight)")
        confirm_row.addWidget(self.confirm_checkbox, 1)
        confirm_row.addWidget(self.confirm_token_edit, 1)
        safety_layout.addLayout(confirm_row)

        root.addWidget(safety_box)

        # 3. Preflight checklist table
        self.preflight_table = QTableWidget(0, 3, self)
        self.preflight_table.setHorizontalHeaderLabels(["Gate", "Status", "Detail"])
        self.preflight_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.preflight_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.preflight_table.verticalHeader().setVisible(False)
        hdr = self.preflight_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.preflight_table.setMaximumHeight(180)
        root.addWidget(self.preflight_table)

        # 4. Operation action buttons
        btn_row = QHBoxLayout()
        self.preflight_btn = QPushButton("Run Preflight", self)
        self.read_btn = QPushButton("Read ROM", self)
        self.verify_btn = QPushButton("Verify ECU", self)
        self.compare_btn = QPushButton("Compare ECU", self)
        self.write_btn = QPushButton("Write ROM", self)
        self.recover_btn = QPushButton("Recover ECU", self)
        self.abort_btn = QPushButton("Abort", self)
        self.abort_btn.setEnabled(False)
        self.close_btn = QPushButton("Close", self)

        self.preflight_btn.clicked.connect(lambda: self.run_preflight("write"))
        self.read_btn.clicked.connect(self._on_read_clicked)
        self.verify_btn.clicked.connect(lambda: self.run_verify())
        self.compare_btn.clicked.connect(lambda: self.run_compare())
        self.write_btn.clicked.connect(lambda: self.run_write())
        self.recover_btn.clicked.connect(self._on_recover_clicked)
        self.abort_btn.clicked.connect(self.request_abort)
        self.close_btn.clicked.connect(self.accept)

        for btn in (
            self.preflight_btn,
            self.read_btn,
            self.verify_btn,
            self.compare_btn,
            self.write_btn,
            self.recover_btn,
            self.abort_btn,
        ):
            btn_row.addWidget(btn)
        btn_row.addStretch(1)
        btn_row.addWidget(self.close_btn)
        root.addLayout(btn_row)

        # 5. State, progress, and log
        prog_row = QHBoxLayout()
        self.state_label = QLabel("State: IDLE", self)
        self.progress_bar = QProgressBar(self)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        prog_row.addWidget(self.state_label)
        prog_row.addWidget(self.progress_bar, 1)
        root.addLayout(prog_row)

        self.log_box = QPlainTextEdit(self)
        self.log_box.setReadOnly(True)
        self.log_box.setMaximumHeight(130)
        root.addWidget(self.log_box)

        self.refresh_providers()
        if self._target_image:
            lbl = self._target_label or f"Active ROM ({len(self._target_image)} bytes)"
            self.image_path_edit.setText(lbl)

    @property
    def state_machine(self) -> FlashStateMachine:
        return self._machine

    @property
    def last_backup_path(self) -> Path | None:
        return self._last_backup_path

    @property
    def last_read_bytes(self) -> bytes | None:
        return self._last_read_bytes

    def set_checksum_verifier(self, verifier: Callable[[bytes], Any] | None) -> None:
        self._checksum_verifier = verifier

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
                self.provider_combo.setCurrentIndex(idx)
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
        if prov is None:
            self.provider_info_label.setText("No FlashProvider plugins registered.")
            return
        caps = provider_capabilities(prov)
        qual = "Bench-Qualified RW" if caps.write_hardware_qualified else "Read-Only / Unqualified RW"
        ecus = ", ".join(getattr(prov, "supported_ecus", ()) or ()) or "generic"
        trans = ", ".join(caps.supported_transports) or "custom"
        self.provider_info_label.setText(
            f"{qual} | ECUs: {ecus} | Transports: {trans} | Block: 0x{caps.block_size:X}"
            + (f" — {caps.notes}" if caps.notes else "")
        )

    def set_target_image(
        self,
        image: bytes | bytearray,
        *,
        rom_definition: RomDefinition | None = None,
        label: str = "",
    ) -> None:
        self._target_image = bytes(image)
        if rom_definition is not None:
            self._rom_definition = rom_definition
        self._target_label = label or f"ROM ({len(self._target_image)} bytes)"
        self.image_path_edit.setText(self._target_label)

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
            backup_dir=bdir,
        )

    def _append_log(self, text: str) -> None:
        self.log_box.appendPlainText(text)

    def _on_machine_state_change(self, state: FlashState, active: bool) -> None:
        self.state_label.setText(f"State: {state.upper()}")
        self.abort_btn.setEnabled(active)
        self.close_btn.setEnabled(not active)
        if self._on_flashing_active_changed is not None:
            self._on_flashing_active_changed(active)

    def _on_progress(self, prog: FlashProgress) -> None:
        self.state_label.setText(f"State: {prog.state.upper()}")
        if prog.bytes_total > 0:
            self.progress_bar.setValue(int(round(prog.fraction * 100.0)))
        if prog.message:
            self._append_log(prog.message)

    def _open_connection(self, provider: FlashProvider) -> Any:
        if self._connection_factory is not None:
            return self._connection_factory(provider)
        return None

    def _close_connection(self, conn: Any) -> None:
        if conn is not None and self._connection_factory is not None:
            close_fn = getattr(conn, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    def _render_preflight(self, report: FlashPreflightReport) -> None:
        self._last_preflight = report
        self.preflight_table.setRowCount(len(report.checks))
        for row, chk in enumerate(report.checks):
            status = "PASS" if chk.passed else ("BLOCK" if chk.blocking else "WARN")
            self.preflight_table.setItem(row, 0, QTableWidgetItem(chk.code))
            self.preflight_table.setItem(row, 1, QTableWidgetItem(status))
            self.preflight_table.setItem(row, 2, QTableWidgetItem(chk.detail))
        if report.expected_token:
            self.confirm_token_edit.setPlaceholderText(f"Type {report.expected_token}")

    def run_preflight(
        self,
        operation: FlashOperation = "write",
        *,
        image: bytes | None = None,
    ) -> FlashPreflightReport | None:
        prov = self.selected_provider()
        if prov is None:
            self._append_log("Preflight aborted: no flasher provider selected.")
            return None
        payload = self._target_image if image is None else bytes(image)
        conn = self._open_connection(prov)
        try:
            report = self._machine.preflight_write(
                prov,
                conn,
                payload,
                rom_definition=self._rom_definition,
                policy=self.current_policy(),
                confirmed=self.confirm_checkbox.isChecked(),
                confirm_token=self.confirm_token_edit.text(),
                operation=operation,
                checksum_verifier=self._checksum_verifier,
            )
            self._render_preflight(report)
            verdict = "PASS" if report.passed else f"BLOCKED ({len(report.blocking_failures)} failure(s))"
            self._append_log(
                f"Preflight ({operation}): {verdict}; token={report.expected_token}"
            )
            return report
        finally:
            self._close_connection(conn)

    def run_read(self, output_path: Path | str | None = None) -> FlashSessionOutcome:
        prov = self.selected_provider()
        if prov is None:
            return FlashSessionOutcome(
                ok=False, operation="read", state="error", error="no flasher provider selected"
            )
        conn = self._open_connection(prov)
        try:
            outcome = self._machine.read_rom(
                prov,
                conn,
                output_path=output_path,
                on_progress=self._on_progress,
            )
            if outcome.ok and outcome.rom_bytes is not None:
                self._last_read_bytes = outcome.rom_bytes
                if self._on_rom_read is not None:
                    self._on_rom_read(outcome.rom_bytes, outcome.backup_path)
            return outcome
        finally:
            self._close_connection(conn)

    def run_verify(self) -> FlashSessionOutcome:
        prov = self.selected_provider()
        if prov is None:
            return FlashSessionOutcome(
                ok=False, operation="verify", state="error", error="no flasher provider selected"
            )
        conn = self._open_connection(prov)
        try:
            return self._machine.verify_rom(
                prov,
                conn,
                self._target_image,
                on_progress=self._on_progress,
            )
        finally:
            self._close_connection(conn)

    def run_compare(self) -> FlashSessionOutcome:
        prov = self.selected_provider()
        if prov is None:
            return FlashSessionOutcome(
                ok=False, operation="compare", state="error", error="no flasher provider selected"
            )
        conn = self._open_connection(prov)
        try:
            return self._machine.compare_rom(
                prov,
                conn,
                self._target_image,
                on_progress=self._on_progress,
            )
        finally:
            self._close_connection(conn)

    def run_write(self) -> FlashSessionOutcome:
        prov = self.selected_provider()
        if prov is None:
            return FlashSessionOutcome(
                ok=False, operation="write", state="error", error="no flasher provider selected"
            )
        mode: FlashWriteMode = (
            "full" if str(self.write_mode_combo.currentData()) == "full" else "block"
        )
        conn = self._open_connection(prov)
        try:
            outcome = self._machine.write_rom(
                prov,
                conn,
                self._target_image,
                rom_definition=self._rom_definition,
                policy=self.current_policy(),
                confirmed=self.confirm_checkbox.isChecked(),
                confirm_token=self.confirm_token_edit.text(),
                mode=mode,
                checksum_verifier=self._checksum_verifier,
                on_progress=self._on_progress,
            )
            if outcome.preflight is not None:
                self._render_preflight(outcome.preflight)
            if outcome.backup_path is not None:
                self._last_backup_path = outcome.backup_path
                try:
                    self._last_backup_bytes = outcome.backup_path.read_bytes()
                except OSError:
                    pass
            return outcome
        finally:
            self._close_connection(conn)

    def run_recovery(self, backup_image: bytes | None = None) -> FlashSessionOutcome:
        prov = self.selected_provider()
        if prov is None:
            return FlashSessionOutcome(
                ok=False, operation="recovery", state="error", error="no flasher provider selected"
            )
        payload = (
            bytes(backup_image)
            if backup_image is not None
            else (self._last_backup_bytes if self._last_backup_bytes is not None else self._target_image)
        )
        conn = self._open_connection(prov)
        try:
            outcome = self._machine.recover_ecu(
                prov,
                conn,
                payload,
                rom_definition=self._rom_definition,
                policy=self.current_policy(),
                confirmed=self.confirm_checkbox.isChecked(),
                confirm_token=self.confirm_token_edit.text(),
                checksum_verifier=self._checksum_verifier,
                on_progress=self._on_progress,
            )
            if outcome.preflight is not None:
                self._render_preflight(outcome.preflight)
            return outcome
        finally:
            self._close_connection(conn)

    def request_abort(self) -> None:
        self._machine.abort()
        self._append_log("Abort requested by operator...")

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
            data = path.read_bytes()
        except OSError as exc:
            QMessageBox.warning(self, "ROM Read Error", f"Failed to read {path}:\n{exc}")
            return
        self.set_target_image(data, label=f"{path.name} ({len(data)} bytes)")

    def _on_browse_backup_dir(self) -> None:
        start_dir = self.backup_dir_edit.text().strip() or (
            self._get_dir("rom") if self._get_dir is not None else ""
        )
        chosen = QFileDialog.getExistingDirectory(self, "Select Backup Directory", start_dir)
        if chosen:
            self.backup_dir_edit.setText(chosen)

    def _on_read_clicked(self) -> None:
        start_dir = self._get_dir("rom") if self._get_dir is not None else ""
        chosen, _ = QFileDialog.getSaveFileName(
            self,
            "Save ECU ROM Readback",
            start_dir,
            "ROM Images (*.bin);;All files (*)",
        )
        out_path = Path(chosen) if chosen else None
        if out_path is not None and self._remember_dir is not None:
            self._remember_dir("rom", out_path)
        self.run_read(output_path=out_path)

    def _on_recover_clicked(self) -> None:
        if self._last_backup_bytes is None and not self._target_image:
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
                return
            try:
                self._last_backup_bytes = Path(chosen).read_bytes()
                self._last_backup_path = Path(chosen)
            except OSError as exc:
                QMessageBox.warning(self, "Backup Read Error", f"Failed to read backup:\n{exc}")
                return
        self.run_recovery()

    def reject(self) -> None:
        if self._machine.is_active:
            self._append_log("Cannot close Flasher dialog while an operation is active.")
            return
        super().reject()

    def closeEvent(self, event) -> None:  # type: ignore[override]
        if self._machine.is_active:
            self._append_log("Cannot close Flasher dialog while an operation is active.")
            event.ignore()
            return
        super().closeEvent(event)


__all__ = ["FlashDialog"]
