"""UI layout builders, badge/control sync, and progress logging for FlashDialog."""

from __future__ import annotations

import hashlib
import json
import time
from typing import TYPE_CHECKING, cast

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialogButtonBox,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from nulz.flashing import (
    FlashCompareReport,
    FlashEcuIdentity,
    FlashProgress,
    is_point_of_no_return_state,
    provider_capabilities,
)
from nulz.flashing.rom_ops import _format_size, format_compare_summary
from nulz.qt_ui.dialogs._dialog_ids import attach_flash_ui_ids
from nulz.qt_ui.theme import MONO_CSS
from nulz.qt_ui.widgets.pill_badge import PillBadge

if TYPE_CHECKING:
    from collections.abc import Mapping

    from nulz.plugins.api import FlashProvider
    from nulz.qt_ui.dialogs.flash_dialog import FlashDialog


def _build_bus_banner(dlg: FlashDialog) -> QWidget:
    dlg._bus_banner = QWidget(dlg)  # noqa: SLF001
    bus_row = QHBoxLayout(dlg._bus_banner)  # noqa: SLF001
    bus_row.setContentsMargins(6, 4, 6, 4)
    dlg.bus_conflict_label = QLabel("", dlg._bus_banner)  # noqa: SLF001
    dlg.bus_conflict_label.setWordWrap(True)
    dlg.disconnect_bus_btn = QPushButton(
        "Disconnect Live Telemetry && Stop Recording",
        dlg._bus_banner,  # noqa: SLF001
    )
    dlg.disconnect_bus_btn.clicked.connect(dlg._on_disconnect_bus_clicked)  # noqa: SLF001
    bus_row.addWidget(dlg.bus_conflict_label, 1)
    bus_row.addWidget(dlg.disconnect_bus_btn)
    dlg._bus_banner.setVisible(False)  # noqa: SLF001
    return dlg._bus_banner  # noqa: SLF001


def _build_ecu_status_frame(dlg: FlashDialog) -> QFrame:
    dlg.ecu_status_frame = QFrame(dlg)
    dlg.ecu_status_frame.setFrameShape(QFrame.Shape.StyledPanel)
    dlg.ecu_status_frame.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    ecu_outer = QVBoxLayout(dlg.ecu_status_frame)
    ecu_outer.setContentsMargins(12, 8, 12, 8)
    ecu_outer.setSpacing(4)

    ecu_row = QHBoxLayout()
    ecu_row.setSpacing(14)
    dlg.ecu_id_badge = QLabel("ECU: Not probed", dlg.ecu_status_frame)
    dlg.ecu_id_badge.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 13px; font-weight: 700;")
    dlg.ecu_boot_badge = QLabel("Bootloader", dlg.ecu_status_frame)
    dlg.ecu_boot_badge.setStyleSheet(f"font-family: {MONO_CSS}; font-weight: 600; color: #F87171;")
    dlg.ecu_boot_badge.setVisible(False)
    dlg.ecu_vbat_badge = QLabel("VBAT: --", dlg.ecu_status_frame)
    dlg.ecu_vbat_badge.setStyleSheet(f"font-family: {MONO_CSS};")

    dlg.settings_btn = QPushButton("Connection Settings...", dlg.ecu_status_frame)
    dlg.settings_btn.setMinimumWidth(136)
    dlg.settings_btn.setToolTip(
        "Open Settings -> Connection to configure the active adapter and channel."
    )
    dlg.settings_btn.clicked.connect(dlg.open_settings_dialog)

    ecu_row.addWidget(dlg.ecu_id_badge)
    ecu_row.addWidget(dlg.ecu_boot_badge)
    ecu_row.addWidget(dlg.ecu_vbat_badge)
    ecu_row.addStretch(1)
    ecu_row.addWidget(dlg.settings_btn)
    ecu_outer.addLayout(ecu_row)

    target_row = QHBoxLayout()
    target_row.setSpacing(8)
    target_lbl = QLabel("Target:", dlg.ecu_status_frame)
    target_lbl.setProperty("role", "muted")
    dlg.provider_combo = QComboBox(dlg.ecu_status_frame)
    dlg.provider_combo.setMinimumHeight(24)
    dlg.provider_combo.currentIndexChanged.connect(dlg._on_provider_changed)  # noqa: SLF001
    target_row.addWidget(target_lbl)
    target_row.addWidget(dlg.provider_combo, 1)

    dlg.kline_baud_label = QLabel("Read Baud:", dlg.ecu_status_frame)
    dlg.kline_baud_label.setProperty("role", "muted")
    dlg.kline_baud_combo = QComboBox(dlg.ecu_status_frame)
    dlg.kline_baud_combo.setMinimumHeight(24)
    dlg.kline_baud_combo.currentIndexChanged.connect(dlg._on_kline_baud_changed)  # noqa: SLF001
    dlg.kline_baud_label.setVisible(False)
    dlg.kline_baud_combo.setVisible(False)
    target_row.addWidget(dlg.kline_baud_label)
    target_row.addWidget(dlg.kline_baud_combo)
    ecu_outer.addLayout(target_row)

    dlg.connection_summary_label = QLabel("", dlg.ecu_status_frame)
    dlg.connection_summary_label.setProperty("role", "muted")
    dlg.connection_summary_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px;")
    dlg.connection_summary_label.setWordWrap(True)
    ecu_outer.addWidget(dlg.connection_summary_label)
    return dlg.ecu_status_frame


def _build_rom_audit_and_supersession(
    dlg: FlashDialog, rom_box: QGroupBox, rom_layout: QVBoxLayout
) -> None:
    audit_row = QHBoxLayout()
    audit_row.setSpacing(12)
    dlg.check_size_badge = QLabel("Size: --", rom_box)
    dlg.check_checksum_badge = QLabel("Checksums: --", rom_box)
    dlg.check_id_badge = QLabel("", rom_box)
    dlg.check_id_badge.setVisible(False)
    for badge in (dlg.check_size_badge, dlg.check_checksum_badge, dlg.check_id_badge):
        badge.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px;")
        audit_row.addWidget(badge)
    audit_row.addStretch(1)
    dlg.fix_checksums_btn = QPushButton("Recalculate Checksums", rom_box)
    dlg.fix_checksums_btn.setVisible(False)
    dlg.fix_checksums_btn.clicked.connect(dlg._on_recalculate_checksums_clicked)  # noqa: SLF001
    audit_row.addWidget(dlg.fix_checksums_btn)
    rom_layout.addLayout(audit_row)

    dlg.supersession_detail_label = QLabel("", rom_box)
    dlg.supersession_detail_label.setWordWrap(True)
    dlg.supersession_detail_label.setProperty("role", "muted")
    dlg.supersession_detail_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px;")
    dlg.supersession_detail_label.setVisible(False)
    rom_layout.addWidget(dlg.supersession_detail_label)


def _build_rom_image_box(dlg: FlashDialog) -> QGroupBox:
    rom_box = QGroupBox("ROM Image", dlg)
    rom_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    rom_layout = QVBoxLayout(rom_box)
    rom_layout.setContentsMargins(12, 8, 12, 8)
    rom_layout.setSpacing(6)

    file_row = QHBoxLayout()
    file_row.setSpacing(8)
    dlg.image_path_edit = QLineEdit(rom_box)
    dlg.image_path_edit.setReadOnly(True)
    dlg.image_path_edit.setPlaceholderText("Select a .bin ROM image (or open one in ROM Editor)")
    dlg.browse_image_btn = QPushButton("Browse...", rom_box)
    dlg.browse_image_btn.setMinimumWidth(96)
    dlg.browse_image_btn.clicked.connect(dlg._on_browse_image)  # noqa: SLF001
    dlg.view_diff_btn = QPushButton("View Diff...", rom_box)
    dlg.view_diff_btn.setMinimumWidth(96)
    dlg.view_diff_btn.setToolTip(
        "Inspect table-by-table changes in the active ROM image before flashing."
    )
    dlg.view_diff_btn.clicked.connect(dlg._on_view_diff_clicked)  # noqa: SLF001
    file_row.addWidget(dlg.image_path_edit, 1)
    file_row.addWidget(dlg.view_diff_btn)
    file_row.addWidget(dlg.browse_image_btn)
    rom_layout.addLayout(file_row)

    dlg.rom_status_label = QLabel("", rom_box)
    dlg.rom_status_label.setProperty("role", "muted")
    dlg.rom_status_label.setWordWrap(True)
    rom_layout.addWidget(dlg.rom_status_label)

    match_row = QHBoxLayout()
    match_row.setSpacing(8)
    dlg.image_match_label = QLabel("Image Match: --", rom_box)
    dlg.image_match_label.setProperty("role", "muted")
    dlg.image_match_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px;")
    dlg.image_match_label.setWordWrap(True)
    dlg.image_match_constraint_chip = PillBadge("Full Write Only", variant="warn", parent=rom_box)
    dlg.image_match_constraint_chip.setVisible(False)
    match_row.addWidget(dlg.image_match_label, 1)
    match_row.addWidget(dlg.image_match_constraint_chip, 0, Qt.AlignmentFlag.AlignVCenter)
    rom_layout.addLayout(match_row)

    _build_rom_audit_and_supersession(dlg, rom_box, rom_layout)
    return rom_box


def _build_action_rows(dlg: FlashDialog, root: QVBoxLayout) -> None:
    primary_row = QHBoxLayout()
    primary_row.setSpacing(10)
    dlg.identify_btn = QPushButton("Identify ECU", dlg)
    dlg.identify_btn.setToolTip("Probe ECU ROM ID, MCU type, flash size, and battery voltage.")
    dlg.read_btn = QPushButton("Read ROM", dlg)
    dlg.read_btn.setToolTip("Read full ECU flash image and save it to disk.")
    dlg.write_btn = QPushButton("Write ROM", dlg)
    dlg.write_btn.setToolTip("Flash the selected ROM image to the ECU (asks for confirmation).")
    dlg.recover_btn = QPushButton("Recover ECU", dlg)
    dlg.recover_btn.setToolTip(
        "Recover an ECU in low-ROM bootloader using a full ROM image (asks for confirmation)."
    )
    for btn in (dlg.identify_btn, dlg.read_btn, dlg.write_btn, dlg.recover_btn):
        btn.setMinimumHeight(40)
        f = btn.font()
        f.setBold(True)
        btn.setFont(f)
        primary_row.addWidget(btn, 1)
    root.addLayout(primary_row)

    tools_row = QHBoxLayout()
    tools_row.setSpacing(8)
    dlg.read_eeprom_btn = QPushButton("Read EEPROM", dlg)
    dlg.read_eeprom_btn.setToolTip("Read the ECU Serial EEPROM via the selected flasher backend.")
    dlg.write_eeprom_btn = QPushButton("Write EEPROM", dlg)
    dlg.write_eeprom_btn.setToolTip(
        "Write an ECU Serial EEPROM image with mandatory automatic pre-write backup."
    )
    dlg.reboot_ecu_btn = QPushButton("Reboot ECU", dlg)
    dlg.reboot_ecu_btn.setToolTip("Reboot the ECU back into normal application mode.")
    dlg.verify_btn = QPushButton("Verify ECU", dlg)
    dlg.compare_btn = QPushButton("Compare ECU", dlg)
    dlg.open_readback_btn = QPushButton("Open Readback...", dlg)
    dlg.open_readback_btn.setEnabled(False)
    dlg.customize_rom_btn = QPushButton("Customize ROM...", dlg)
    dlg.customize_rom_btn.setToolTip(
        "Build, update, or revert modular custom ROM features from a clean readback or .bin image."
    )
    dlg.customize_rom_btn.setVisible(False)
    for btn in (
        dlg.read_eeprom_btn,
        dlg.write_eeprom_btn,
        dlg.reboot_ecu_btn,
        dlg.verify_btn,
        dlg.compare_btn,
        dlg.open_readback_btn,
        dlg.customize_rom_btn,
    ):
        tools_row.addWidget(btn)
    tools_row.addStretch(1)
    root.addLayout(tools_row)


def _wire_action_buttons(dlg: FlashDialog) -> None:
    for btn in (
        dlg.disconnect_bus_btn,
        dlg.settings_btn,
        dlg.identify_btn,
        dlg.view_diff_btn,
        dlg.browse_image_btn,
        dlg.fix_checksums_btn,
        dlg.read_btn,
        dlg.read_eeprom_btn,
        dlg.write_eeprom_btn,
        dlg.reboot_ecu_btn,
        dlg.verify_btn,
        dlg.compare_btn,
        dlg.write_btn,
        dlg.recover_btn,
        dlg.open_readback_btn,
        dlg.customize_rom_btn,
        dlg.abort_btn,
        dlg.clear_log_btn,
        dlg.close_btn,
    ):
        btn.setAutoDefault(False)
        btn.setDefault(False)

    dlg.identify_btn.clicked.connect(dlg._on_identify_clicked)  # noqa: SLF001
    dlg.customize_rom_btn.clicked.connect(dlg._on_customize_rom_clicked)  # noqa: SLF001
    dlg.read_btn.clicked.connect(dlg._on_read_clicked)  # noqa: SLF001
    dlg.read_eeprom_btn.clicked.connect(dlg._on_read_eeprom_clicked)  # noqa: SLF001
    dlg.write_eeprom_btn.clicked.connect(dlg._on_write_eeprom_clicked)  # noqa: SLF001
    dlg.reboot_ecu_btn.clicked.connect(dlg._on_reboot_ecu_clicked)  # noqa: SLF001
    dlg.verify_btn.clicked.connect(dlg._on_verify_clicked)  # noqa: SLF001
    dlg.compare_btn.clicked.connect(dlg._on_compare_clicked)  # noqa: SLF001
    dlg.write_btn.clicked.connect(dlg._on_write_clicked)  # noqa: SLF001
    dlg.recover_btn.clicked.connect(dlg._on_recover_clicked)  # noqa: SLF001
    dlg.open_readback_btn.clicked.connect(dlg._on_open_readback_clicked)  # noqa: SLF001
    dlg.abort_btn.clicked.connect(dlg.request_abort)
    dlg.close_btn.clicked.connect(dlg.accept)


def build_flash_dialog_ui(dlg: FlashDialog) -> None:
    root = QVBoxLayout(dlg)
    root.setContentsMargins(14, 12, 14, 12)
    root.setSpacing(10)

    root.addWidget(_build_bus_banner(dlg))
    root.addWidget(_build_ecu_status_frame(dlg))
    root.addWidget(_build_rom_image_box(dlg))
    _build_action_rows(dlg, root)

    dlg.abort_btn = QPushButton("Abort", dlg)
    dlg.abort_btn.setEnabled(False)
    dlg.clear_log_btn = QPushButton("Clear Log", dlg)
    dlg._close_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, dlg)  # noqa: SLF001
    close_btn = cast(
        "QPushButton | None",
        dlg._close_box.button(QDialogButtonBox.StandardButton.Close),  # noqa: SLF001
    )
    if close_btn is None:
        close_btn = dlg._close_box.addButton(QDialogButtonBox.StandardButton.Close)  # noqa: SLF001
    dlg.close_btn = close_btn

    _wire_action_buttons(dlg)

    prog_row = QHBoxLayout()
    prog_row.setSpacing(8)
    dlg.state_label = QLabel("State: IDLE", dlg)
    dlg.state_label.setStyleSheet(f"font-family: {MONO_CSS}; font-weight: 600;")
    dlg.progress_bar = QProgressBar(dlg)
    dlg.progress_bar.setRange(0, 100)
    dlg.progress_bar.setValue(0)
    dlg.progress_bar.setFormat("%p%")
    prog_row.addWidget(dlg.state_label)
    prog_row.addWidget(dlg.progress_bar, 1)
    prog_row.addWidget(dlg.abort_btn)
    prog_row.addWidget(dlg.clear_log_btn)
    root.addLayout(prog_row)

    dlg.log_box = QPlainTextEdit(dlg)
    dlg.log_box.setReadOnly(True)
    dlg.log_box.setPlaceholderText("Flash session log will appear here...")
    dlg.log_box.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px;")
    dlg.log_box.setMaximumBlockCount(2000)
    dlg.log_box.setMinimumHeight(130)
    dlg.clear_log_btn.clicked.connect(dlg.log_box.clear)
    root.addWidget(dlg.log_box, 1)
    root.addWidget(dlg._close_box)  # noqa: SLF001
    attach_flash_ui_ids(dlg)


def refresh_kline_baud_controls(dlg: FlashDialog, prov: FlashProvider | None) -> None:
    options_fn = getattr(prov, "read_baud_options", None) if prov is not None else None
    set_fn = getattr(prov, "set_read_baudrate", None) if prov is not None else None
    if not (callable(options_fn) and callable(set_fn)):
        dlg.kline_baud_label.setVisible(False)
        dlg.kline_baud_combo.setVisible(False)
        return
    raw_options = options_fn()
    options = (
        tuple((str(lbl), int(baud)) for lbl, baud in raw_options)
        if isinstance(raw_options, (list, tuple))
        else ()
    )
    current_baud = int(getattr(prov, "read_baudrate", options[0][1] if options else 10_400))
    with QSignalBlocker(dlg.kline_baud_combo):
        dlg.kline_baud_combo.clear()
        sel_idx = 0
        for idx, (label, baud) in enumerate(options):
            dlg.kline_baud_combo.addItem(label, baud)
            if baud == current_baud:
                sel_idx = idx
        dlg.kline_baud_combo.setCurrentIndex(sel_idx)
    dlg.kline_baud_label.setVisible(True)
    dlg.kline_baud_combo.setVisible(True)


def _format_adapter_summary_channel(tid: str, ch: str, friendly: str) -> str:
    if tid == "sm2":
        from nulz.transport.sm2_defs import format_sm2_channel_label  # noqa: PLC0415

        return friendly or format_sm2_channel_label(ch)
    if friendly and ch not in friendly and not ch.lower().endswith(".dll"):
        return f"{friendly} ({ch})"
    if friendly:
        return friendly
    if ch.lower().endswith(".dll"):
        return ch.replace("\\", "/").rsplit("/", 1)[-1]
    return ch


def refresh_connection_summary(dlg: FlashDialog) -> None:
    prov = dlg.selected_provider()
    if prov is None:
        dlg.connection_summary_label.setText("No backend selected")
        dlg.connection_summary_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px;")
        return
    compat_err = dlg._transport_compatibility_error(prov)  # noqa: SLF001
    if compat_err:
        dlg.connection_summary_label.setText(compat_err)
        dlg.connection_summary_label.setStyleSheet(
            f"font-family: {MONO_CSS}; font-size: 11px; color: #F59E0B;"
        )
        return
    caps = provider_capabilities(prov)
    if dlg._connection_factory is not None:  # noqa: SLF001
        adapter_desc = dlg._channel_label or dlg._channel or "Custom connection"  # noqa: SLF001
    elif caps.supported_transports == ("simulated",):
        adapter_desc = "In-memory simulator"
    else:
        tid = dlg._transport_provider or "unconfigured"  # noqa: SLF001
        ch = dlg._channel.strip()  # noqa: SLF001
        if ch:
            ch_txt = _format_adapter_summary_channel(tid, ch, dlg._channel_label.strip())  # noqa: SLF001
            adapter_desc = f"{tid} · {ch_txt}"
        else:
            adapter_desc = tid
    short_name = {"j2534.uds": "UDS CAN"}.get(prov.provider_id, prov.display_name)
    parts = [f"Adapter: {adapter_desc}", short_name]
    if callable(getattr(prov, "read_baud_options", None)):
        baud = int(getattr(prov, "read_baudrate", 10_400))
        parts.append(f"{baud} bps")
    dlg.connection_summary_label.setText(" · ".join(parts))
    dlg.connection_summary_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px;")


def update_vbat_badge(dlg: FlashDialog, eff_v: float | None) -> None:
    if eff_v is not None:
        dlg._last_voltage = eff_v  # noqa: SLF001
    if eff_v is None:
        dlg.ecu_vbat_badge.setText("VBAT: --")
        dlg.ecu_vbat_badge.setStyleSheet(f"font-family: {MONO_CSS};")
    else:
        dlg.ecu_vbat_badge.setText(f"VBAT: {eff_v:.2f} V")
        if eff_v < 11.0:
            dlg.ecu_vbat_badge.setStyleSheet(
                f"font-family: {MONO_CSS}; font-weight: 600; color: #F87171;"
            )
        else:
            dlg.ecu_vbat_badge.setStyleSheet(f"font-family: {MONO_CSS};")


def refresh_ecu_status_badges(
    dlg: FlashDialog,
    ident: FlashEcuIdentity | None,
    voltage: float | None = None,
) -> None:
    dlg._last_identity = ident  # noqa: SLF001
    eff_v = (
        voltage if voltage is not None else (ident.battery_voltage if ident is not None else None)
    )
    if ident is None:
        dlg.ecu_id_badge.setText("ECU: Not probed")
        dlg.ecu_id_badge.setToolTip("")
        dlg.ecu_boot_badge.setVisible(False)
    else:
        size_part = f" · {_format_size(ident.rom_size)}" if ident.rom_size > 0 else ""
        mcu_part = f" · {ident.mcu}" if ident.mcu else ""
        dlg.ecu_id_badge.setText(f"ECU: {ident.display_id}{mcu_part}{size_part}")
        tip_parts = [f"ECU ID: {ident.ecu_id or ident.display_id}"]
        if ident.rom_id:
            tip_parts.append(f"ROM ID: {ident.rom_id}")
        for k, v in (ident.extra or {}).items():
            tip_parts.append(f"{k}: {v}")
        dlg.ecu_id_badge.setToolTip("\n".join(tip_parts))
        dlg.ecu_boot_badge.setVisible(bool(ident.in_bootloader))
    update_vbat_badge(dlg, eff_v)


def canonical_transport_options(options: Mapping[str, object]) -> str:
    """Return a deterministic string representation of transport options for equality checks."""
    return json.dumps(dict(options), sort_keys=True, default=repr)


def reset_ecu_session_state(dlg: FlashDialog) -> None:
    """Clear ECU identity, VBAT, and ECU baselines on target/adapter change."""
    if dlg._reference_image is not None and (  # noqa: SLF001
        dlg._reference_image is dlg._ecu_baseline_bytes  # noqa: SLF001
        or dlg._reference_image is dlg._last_read_bytes  # noqa: SLF001
    ):
        dlg._reference_image = None  # noqa: SLF001
    dlg._ecu_baseline_bytes = None  # noqa: SLF001
    dlg._last_read_bytes = None  # noqa: SLF001
    dlg._last_read_path = None  # noqa: SLF001
    dlg._last_voltage = None  # noqa: SLF001
    dlg._refresh_ecu_status_badges(None, None)  # noqa: SLF001


def refresh_target_display(dlg: FlashDialog) -> None:
    img = dlg._target_image  # noqa: SLF001
    if not img:
        dlg.image_path_edit.clear()
        dlg.image_path_edit.setToolTip("")
        dlg.rom_status_label.setText("No ROM image selected.")
        return
    sha8 = hashlib.sha256(img).hexdigest()[:8].upper()
    lbl = dlg._target_label or f"ROM ({_format_size(len(img))})"  # noqa: SLF001
    dlg.image_path_edit.setText(lbl)
    dlg.image_path_edit.setToolTip(f"{lbl} ({_format_size(len(img))}, SHA-256: {sha8})")
    parts: list[str] = [_format_size(len(img)), f"SHA-256: {sha8}"]
    if dlg._rom_definition is not None:  # noqa: SLF001
        parts.append(dlg._rom_definition.rom_id.xmlid)  # noqa: SLF001
    if dlg._active_rom_session is not None:  # noqa: SLF001
        parts.append(
            "in-memory, unsaved edits"
            if dlg._target_dirty  # noqa: SLF001
            else "in-memory"
        )
    elif dlg._target_dirty:  # noqa: SLF001
        parts.append("unsaved edits")
    if dlg._target_mirror_mismatches > 0:  # noqa: SLF001
        parts.append(f"{dlg._target_mirror_mismatches} mirror mismatch(es)")  # noqa: SLF001
    dlg.rom_status_label.setText(" · ".join(parts))


def set_badge(label: QLabel, text: str, level: str = "normal", tooltip: str = "") -> None:
    colors = {
        "normal": "",
        "warn": " color: #FBBF24;",
        "bad": " color: #F87171; font-weight: 600;",
    }
    label.setText(text)
    label.setToolTip(tooltip)
    label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px;{colors.get(level, '')}")


def _sync_eeprom_and_reboot_buttons(
    dlg: FlashDialog,
    prov: FlashProvider | None,
    *,
    can_run: bool,
) -> None:
    caps = provider_capabilities(prov) if prov is not None else None
    eep_capable = bool(caps and caps.supports_eeprom)
    has_eeprom = (
        prov is not None
        and callable(getattr(prov, "read_eeprom", None))
        and (eep_capable or getattr(caps, "eeprom_size", 0) == 0)
    )
    has_write_eeprom = (
        prov is not None
        and callable(getattr(prov, "write_eeprom", None))
        and (eep_capable or getattr(caps, "eeprom_size", 0) == 0)
    )
    eep_desc = (caps.eeprom_description or "").strip() if caps is not None else ""
    eep_size = max(0, int(caps.eeprom_size)) if caps is not None else 0
    eep_label = eep_desc or (
        f"{_format_size(eep_size)} Serial EEPROM" if eep_size > 0 else "ECU Serial EEPROM"
    )
    if has_eeprom:
        dlg.read_eeprom_btn.setToolTip(f"Read {eep_label} via the selected flasher backend.")
    if has_write_eeprom:
        dlg.write_eeprom_btn.setToolTip(
            f"Write {eep_label} image with mandatory automatic pre-write backup."
        )
    dlg.read_eeprom_btn.setVisible(has_eeprom)
    dlg.read_eeprom_btn.setEnabled(can_run and has_eeprom)
    dlg.write_eeprom_btn.setVisible(has_write_eeprom)
    dlg.write_eeprom_btn.setEnabled(can_run and has_write_eeprom)
    has_reboot_ecu = (
        prov is not None
        and callable(getattr(prov, "reboot_ecu", None))
        and (
            bool(caps and caps.supports_reboot)
            or caps is None
            or not hasattr(caps, "supports_reboot")
        )
    )
    dlg.reboot_ecu_btn.setVisible(has_reboot_ecu)
    dlg.reboot_ecu_btn.setEnabled(can_run and has_reboot_ecu)


def sync_flash_controls(dlg: FlashDialog) -> None:
    active = dlg.is_operation_active
    ponr = dlg._machine.is_point_of_no_return or is_point_of_no_return_state(  # noqa: SLF001
        dlg._current_state  # noqa: SLF001
    )
    prov = dlg.selected_provider()
    caps = provider_capabilities(prov) if prov is not None else None
    has_img = bool(dlg._target_image)  # noqa: SLF001
    conflict_reason = dlg._bus_conflict_reason(prov)  # noqa: SLF001
    dlg._refresh_bus_conflict_banner(reason=conflict_reason)  # noqa: SLF001
    compat_error = dlg._transport_compatibility_error(prov)  # noqa: SLF001
    can_run = (not active) and (prov is not None) and (not conflict_reason) and (not compat_error)

    for widget in (
        dlg.provider_combo,
        dlg.kline_baud_combo,
        dlg.browse_image_btn,
        dlg.fix_checksums_btn,
    ):
        widget.setEnabled(not active)

    can_diff = (not active) and dlg._can_view_diff()  # noqa: SLF001
    dlg.view_diff_btn.setEnabled(can_diff)
    dlg.view_diff_btn.setToolTip(
        "Inspect table-by-table changes in the active ROM image before flashing."
        if can_diff
        else "Available when the active ROM Editor session has edits or a compare ROM."
    )

    dlg.disconnect_bus_btn.setEnabled(not active)
    dlg.settings_btn.setEnabled(not active)
    dlg.identify_btn.setEnabled(can_run)
    dlg.read_btn.setEnabled(can_run and bool(caps and caps.supports_read))
    _sync_eeprom_and_reboot_buttons(dlg, prov, can_run=can_run)
    dlg.verify_btn.setEnabled(can_run and has_img and bool(caps and caps.supports_verify))
    dlg.compare_btn.setEnabled(can_run and has_img and bool(caps and caps.supports_read))
    dlg.write_btn.setEnabled(can_run and has_img and bool(caps and caps.supports_write))
    dlg.recover_btn.setEnabled(can_run and bool(caps and caps.supports_recovery))
    dlg.open_readback_btn.setEnabled(
        (not active)
        and (dlg._on_rom_read is not None)  # noqa: SLF001
        and (dlg._last_read_path is not None)  # noqa: SLF001
        and (dlg._last_read_bytes is not None)  # noqa: SLF001
    )
    has_builders = bool(
        dlg._has_rom_builders is not None  # noqa: SLF001
        and dlg._has_rom_builders()  # noqa: SLF001
        and dlg._on_open_rom_builder is not None  # noqa: SLF001
    )
    dlg.customize_rom_btn.setVisible(has_builders)
    dlg.customize_rom_btn.setEnabled((not active) and has_builders)
    dlg.abort_btn.setEnabled(active and not ponr)
    dlg.abort_btn.setToolTip(
        "Abort locked during active flash erase/write to prevent corrupting the ECU."
        if (active and ponr)
        else "Cancel the current operation at the next safe checkpoint."
    )
    dlg.close_btn.setEnabled(not active)


def _should_log_block_change(dlg: FlashDialog, prog: FlashProgress) -> bool:
    block_changed = (
        prog.block_index is not None and prog.block_index != dlg._last_progress_block  # noqa: SLF001
    )
    if not (block_changed and prog.block_total is not None and prog.block_total > 0):
        return False
    blk_total = prog.block_total
    blk_idx = prog.block_index or 0
    if not (0 < blk_idx < blk_total):
        return False
    last_logged = dlg._last_logged_progress_block  # noqa: SLF001
    if blk_total <= 32:
        return blk_idx != last_logged
    log_step = max(1, blk_total // 16)
    prev_bucket = (last_logged // log_step) if last_logged is not None else 0
    return (blk_idx // log_step) > prev_bucket


def _update_progress_bar(dlg: FlashDialog, prog: FlashProgress) -> None:
    if prog.bytes_total <= 0:
        return
    pct = max(0, min(100, round(100.0 * prog.bytes_done / prog.bytes_total)))
    dlg.progress_bar.setValue(pct)
    blk_suffix = (
        f" · blk {prog.block_index}/{prog.block_total}"
        if prog.block_index is not None and prog.block_total is not None and prog.block_total > 0
        else ""
    )
    now = time.monotonic()
    if (
        prog.state != dlg._transfer_state  # noqa: SLF001
        or prog.bytes_done < dlg._transfer_start_bytes  # noqa: SLF001
    ):
        dlg._transfer_state = prog.state  # noqa: SLF001
        if prog.bytes_done > 0:
            dlg._transfer_started_at = now  # noqa: SLF001
            dlg._transfer_start_bytes = prog.bytes_done  # noqa: SLF001
        else:
            dlg._transfer_started_at = 0.0  # noqa: SLF001
            dlg._transfer_start_bytes = 0  # noqa: SLF001
    elif dlg._transfer_started_at <= 0.0 and prog.bytes_done > 0:  # noqa: SLF001
        dlg._transfer_started_at = now  # noqa: SLF001
        dlg._transfer_start_bytes = prog.bytes_done  # noqa: SLF001

    started_at = dlg._transfer_started_at  # noqa: SLF001
    elapsed = now - started_at if started_at > 0.0 else 0.0
    transferred = prog.bytes_done - dlg._transfer_start_bytes  # noqa: SLF001
    if elapsed >= 0.4 and transferred > 0 and 0 < prog.bytes_done < prog.bytes_total:
        rate_bps = transferred / elapsed
        rate_kib = rate_bps / 1024.0
        rem_s = max(0.0, (prog.bytes_total - prog.bytes_done) / rate_bps)
        rem_m, rem_sec = divmod(round(rem_s), 60)
        eta = f"{rem_m}m {rem_sec:02d}s" if rem_m > 0 else f"{rem_sec}s"
        dlg.progress_bar.setFormat(f"%p%{blk_suffix}  ({rate_kib:.1f} KB/s, ETA {eta})")
    else:
        dlg.progress_bar.setFormat(f"%p%{blk_suffix}")


def handle_progress(dlg: FlashDialog, prog: FlashProgress) -> None:
    if dlg._closed:  # noqa: SLF001
        return
    dlg._current_state = prog.state  # noqa: SLF001
    dlg.state_label.setText(f"State: {prog.state.upper()}")
    if prog.battery_voltage is not None:
        dlg._op_live_vbat = prog.battery_voltage  # noqa: SLF001
    if prog.ecu_identity is not None:
        eff_v = (
            dlg._op_live_vbat  # noqa: SLF001
            if dlg._op_live_vbat is not None  # noqa: SLF001
            else (
                prog.ecu_identity.battery_voltage
                if prog.ecu_identity.battery_voltage is not None
                else dlg._last_voltage  # noqa: SLF001
            )
        )
        dlg._refresh_ecu_status_badges(prog.ecu_identity, eff_v)  # noqa: SLF001
        dlg._run_local_image_audit()  # noqa: SLF001
    elif prog.battery_voltage is not None:
        update_vbat_badge(dlg, prog.battery_voltage)
    _update_progress_bar(dlg, prog)
    if prog.message:
        state_changed = prog.state != dlg._last_progress_state  # noqa: SLF001
        if state_changed:
            dlg._last_logged_progress_block = None  # noqa: SLF001
        is_final = prog.bytes_total > 0 and prog.bytes_done >= prog.bytes_total
        log_block_change = _should_log_block_change(dlg, prog)
        if state_changed or log_block_change or is_final or prog.bytes_total == 0:
            blk_note = (
                f" [blk {prog.block_index}/{prog.block_total}]"
                if prog.block_index is not None
                and prog.block_index > 0
                and prog.block_total is not None
                and prog.block_total > 0
                and prog.state in {"backup", "reading", "verifying", "writing", "recovering"}
                else ""
            )
            line = f"[{prog.state.upper()}] {prog.message}{blk_note}"
            if line != dlg._last_progress_log_line:  # noqa: SLF001
                dlg._append_log(line)  # noqa: SLF001
                dlg._last_progress_log_line = line  # noqa: SLF001
                if prog.block_index is not None:
                    dlg._last_logged_progress_block = prog.block_index  # noqa: SLF001
        dlg._last_progress_state = prog.state  # noqa: SLF001
        dlg._last_progress_block = prog.block_index  # noqa: SLF001
    dlg._sync_controls()  # noqa: SLF001


def log_compare_report(
    dlg: FlashDialog,
    report: FlashCompareReport,
    *,
    log_summary: bool = True,
) -> None:
    dlg._append_log(  # noqa: SLF001
        f"Compare: ECU {_format_size(report.ecu_size)} (SHA-256: {report.ecu_sha256[:12]}) vs "
        f"image {_format_size(report.image_size)} (SHA-256: {report.image_sha256[:12]})"
    )
    if report.identical:
        if log_summary and report.ecu_sha256 != report.image_sha256:
            prov = dlg.selected_provider()
            prot_end = (
                max(0, int(provider_capabilities(prov).protected_prefix_bytes or 0))
                if prov is not None
                else 0
            )
            dlg._append_log(format_compare_summary(report, protected_prefix_bytes=prot_end))  # noqa: SLF001
        return
    dlg._append_log(  # noqa: SLF001
        f"Differing bytes: {report.differing_bytes} across blocks: "
        + ", ".join(str(b) for b in report.differing_blocks)
    )
    for region in report.diff_regions[:32]:
        end = region.offset + region.length
        dlg._append_log(  # noqa: SLF001
            f"  diff 0x{region.offset:06X}..0x{end:06X} "
            f"({region.length} B, block {region.block_index})"
        )
    if len(report.diff_regions) > 32:
        dlg._append_log(  # noqa: SLF001
            f"  ... {len(report.diff_regions) - 32} additional region(s) omitted from log"
        )
    if report.diff_regions_truncated:
        dlg._append_log("  (diff region list truncated at 256 contiguous runs)")  # noqa: SLF001
