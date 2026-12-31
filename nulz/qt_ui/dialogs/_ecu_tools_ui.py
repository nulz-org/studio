"""UI tab builders and table population helpers for EcuToolsDialog."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nulz.model import format_bitrate_label
from nulz.qt_ui.dialogs._dtc_dialog_transport import target_compatibility_reason
from nulz.qt_ui.theme import configure_form_layout
from nulz.transport.sm2_defs import format_sm2_channel_label

if TYPE_CHECKING:
    from collections.abc import Mapping

    from nulz.diagnostics import LearningTableSnapshot
    from nulz.qt_ui.dialogs.ecu_tools_dialog import EcuToolsDialog


def build_ecu_tools_id_tab(dlg: EcuToolsDialog) -> QWidget:
    tab = QWidget(dlg)
    lay = QVBoxLayout(tab)
    lay.setSpacing(8)

    btn_row = QHBoxLayout()
    dlg.info_btn = QPushButton("Read ECU Info", tab)
    dlg.info_btn.clicked.connect(dlg._on_read_ecu_info_clicked)  # noqa: SLF001
    btn_row.addWidget(dlg.info_btn)

    dlg.probe_btn = QPushButton("Probe Capabilities", tab)
    dlg.probe_btn.clicked.connect(dlg._on_probe_capabilities_clicked)  # noqa: SLF001
    btn_row.addWidget(dlg.probe_btn)

    dlg.copy_info_btn = QPushButton("Copy Info", tab)
    dlg.copy_info_btn.clicked.connect(dlg.copy_ecu_info)
    btn_row.addWidget(dlg.copy_info_btn)
    btn_row.addStretch(1)
    lay.addLayout(btn_row)

    id_box = QGroupBox("ECU Identification", tab)
    id_form = configure_form_layout(QFormLayout(id_box), spacing=6)
    dlg.vin_label = QLabel("--", id_box)
    dlg.cal_label = QLabel("--", id_box)
    dlg.ecu_id_label = QLabel("--", id_box)
    dlg.part_label = QLabel("--", id_box)
    for lbl in (dlg.vin_label, dlg.cal_label, dlg.ecu_id_label, dlg.part_label):
        lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    id_form.addRow("VIN:", dlg.vin_label)
    id_form.addRow("Calibration ID / CVN:", dlg.cal_label)
    id_form.addRow("ECU ID:", dlg.ecu_id_label)
    id_form.addRow("Part Number:", dlg.part_label)
    lay.addWidget(id_box)

    ext_box = QGroupBox("Extended ECU Info && Capabilities", tab)
    ext_lay = QVBoxLayout(ext_box)
    dlg.extra_table = QTableWidget(0, 2, ext_box)
    dlg.extra_table.setHorizontalHeaderLabels(["Field", "Value"])
    dlg.extra_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    dlg.extra_table.verticalHeader().setVisible(False)
    eh = dlg.extra_table.horizontalHeader()
    eh.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
    eh.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
    ext_lay.addWidget(dlg.extra_table)
    lay.addWidget(ext_box, 1)
    return tab


def build_ecu_tools_ltv_tab(dlg: EcuToolsDialog) -> QWidget:
    tab = QWidget(dlg)
    lay = QVBoxLayout(tab)
    lay.setSpacing(8)

    btn_row = QHBoxLayout()
    dlg.ltv_btn = QPushButton("Refresh LTV", tab)
    dlg.ltv_btn.clicked.connect(dlg._on_refresh_ltv_clicked)  # noqa: SLF001
    btn_row.addWidget(dlg.ltv_btn)
    btn_row.addStretch(1)
    lay.addLayout(btn_row)

    ltv_box = QGroupBox("Learning Table Values (A/F Learning && Trims)", tab)
    ltv_lay = QVBoxLayout(ltv_box)
    dlg.trims_table = QTableWidget(0, 3, ltv_box)
    dlg.trims_table.setHorizontalHeaderLabels(["Parameter / Band", "Range / Scope", "Value"])
    dlg.trims_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    th = dlg.trims_table.horizontalHeader()
    th.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    th.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
    th.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
    ltv_lay.addWidget(dlg.trims_table)
    lay.addWidget(ltv_box, 1)

    grid_box = QGroupBox("Fine Learning Knock Correction Grid", tab)
    grid_lay = QVBoxLayout(grid_box)
    dlg.grid_table = QTableWidget(0, 0, grid_box)
    dlg.grid_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    grid_lay.addWidget(dlg.grid_table)
    lay.addWidget(grid_box, 1)
    return tab


def build_ecu_tools_reset_tab(dlg: EcuToolsDialog) -> QWidget:
    tab = QWidget(dlg)
    lay = QVBoxLayout(tab)
    lay.setSpacing(8)

    reset_box = QGroupBox("ECU Reset / Learned Value Reset", tab)
    reset_lay = QHBoxLayout(reset_box)
    dlg.reset_mode_combo = QComboBox(reset_box)
    dlg.reset_mode_combo.addItem("Reset Learned Values / Clear DTCs", "learned")
    reset_lay.addWidget(dlg.reset_mode_combo, 1)

    dlg.reset_btn = QPushButton("Execute Reset...", reset_box)
    dlg.reset_btn.clicked.connect(dlg._on_execute_reset_clicked)  # noqa: SLF001
    reset_lay.addWidget(dlg.reset_btn)
    lay.addWidget(reset_box)

    note = QLabel(
        "Ensure ignition is ON with engine OFF before executing a reset. "
        "Learned trims, readiness monitors, or active dynamic watch plans may be cleared.",
        tab,
    )
    note.setWordWrap(True)
    lay.addWidget(note)
    lay.addStretch(1)
    return tab


def populate_ltv_trims_table(table: QTableWidget, snap: LearningTableSnapshot) -> None:
    rows: list[tuple[str, str, str]] = [
        (
            band.band_label,
            band.range_label,
            f"{band.value:+.2f} {band.unit}".strip(),
        )
        for band in snap.af_bands
    ]
    for fld in snap.summary_fields:
        fmt = f"{fld.value:.{max(0, fld.digits)}f}"
        rows.append((fld.label, snap.protocol_id, f"{fmt} {fld.unit}".strip()))

    table.setRowCount(len(rows))
    for idx, (col0, col1, col2) in enumerate(rows):
        table.setItem(idx, 0, QTableWidgetItem(col0))
        table.setItem(idx, 1, QTableWidgetItem(col1))
        table.setItem(idx, 2, QTableWidgetItem(col2))


def populate_ltv_knock_grid(table: QTableWidget, snap: LearningTableSnapshot) -> None:
    grid = snap.knock_grid
    if grid is None or not grid.values:
        table.setRowCount(0)
        table.setColumnCount(0)
        return
    n_rows = len(grid.values)
    n_cols = len(grid.values[0])
    table.setRowCount(n_rows)
    table.setColumnCount(n_cols)
    table.setHorizontalHeaderLabels([f"{x:g}" for x in grid.x_breakpoints])
    table.setVerticalHeaderLabels([f"{y:g}" for y in grid.y_breakpoints])
    for r in range(n_rows):
        for c in range(n_cols):
            v = grid.values[r][c]
            if not math.isfinite(v):
                item = QTableWidgetItem("--")
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            else:
                item = QTableWidgetItem(f"{v:+.2f}")
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                if v < -0.5:
                    item.setBackground(QColor(180, 40, 40, 120))
                elif v > 0.5:
                    item.setBackground(QColor(34, 150, 70, 110))
            table.setItem(r, c, item)


def populate_ecu_tools_extra_table(table: QTableWidget, rows: Mapping[str, str]) -> None:
    items = list(rows.items())
    table.setRowCount(len(items))
    for idx, (k, v) in enumerate(items):
        table.setItem(idx, 0, QTableWidgetItem(k))
        table.setItem(idx, 1, QTableWidgetItem(v))


def update_ecu_tools_adapter_label(dlg: EcuToolsDialog) -> None:
    if dlg._connection_factory is not None and dlg._transport_registry is None:  # noqa: SLF001
        dlg.adapter_label.setText("Adapter: custom diagnostic connection")
        dlg.adapter_label.setVisible(True)
        return
    if dlg._transport_registry is None:  # noqa: SLF001
        dlg.adapter_label.setText("")
        dlg.adapter_label.setVisible(False)
        return
    ch_disp = (
        dlg._channel_label  # noqa: SLF001
        or (
            format_sm2_channel_label(dlg._channel)  # noqa: SLF001
            if (dlg._transport_provider == "sm2" and dlg._channel)  # noqa: SLF001
            else dlg._channel  # noqa: SLF001
        )
        or "(not selected)"
    )
    proto = (
        f"{dlg._transport_provider}/{dlg._transport_interface}"  # noqa: SLF001
        if dlg._transport_interface  # noqa: SLF001
        else (dlg._transport_provider or "none")  # noqa: SLF001
    )
    dlg.adapter_label.setVisible(True)
    if dlg._transport_provider == "serial-kline":  # noqa: SLF001
        dlg.adapter_label.setText(f"Adapter: {proto} \u00b7 {ch_disp}")
        return
    br_txt = format_bitrate_label(dlg._bitrate, can_unit="kbps")  # noqa: SLF001
    dlg.adapter_label.setText(f"Adapter: {proto} \u00b7 {ch_disp} \u00b7 {br_txt}")


def sync_ecu_tools_controls(
    dlg: EcuToolsDialog,
    *,
    preserve_status: bool = False,
    prev_enabled: tuple[bool, bool, bool, bool] | None = None,
) -> None:
    if dlg._worker_busy:  # noqa: SLF001
        return
    prev_text = dlg.status_label.text()
    prev_tip = dlg.status_label.toolTip()
    sess = dlg.current_session()
    tgt = dlg.current_target()
    has_model = getattr(dlg.controller, "model", None) is not None
    dlg._sync_reset_mode_combo(dlg._desired_reset_modes(sess, tgt))  # noqa: SLF001

    if sess is not None:
        conn = getattr(sess, "connection", None)
        cfg = getattr(conn, "config", None) if conn is not None else None
        listen_only = bool(getattr(cfg, "listen_only", True))
        is_open = bool(getattr(sess, "is_open", False) and getattr(conn, "is_open", False))
        can_tx = is_open and not listen_only
        dlg.info_btn.setEnabled(can_tx)
        dlg.probe_btn.setEnabled(can_tx)
        dlg.reset_btn.setEnabled(can_tx)
        dlg.reset_mode_combo.setEnabled(can_tx)
        dlg.ltv_btn.setEnabled(can_tx)
        if not is_open:
            dlg._set_status(  # noqa: SLF001
                "Selected diagnostic session is closed; active ECU Info / Reset disabled."
            )
        elif listen_only:
            dlg._set_status(  # noqa: SLF001
                "Session is in listen-only mode; active ECU Info / Reset disabled."
            )
        else:
            dlg._set_status(f"Ready ({sess.protocol_id}).")  # noqa: SLF001
    elif tgt is not None:
        incompat = target_compatibility_reason(dlg, tgt)
        can_run = not incompat
        dlg.info_btn.setEnabled(can_run)
        dlg.probe_btn.setEnabled(can_run)
        dlg.ltv_btn.setEnabled(can_run)
        dlg.reset_btn.setEnabled(can_run and tgt.supports_clear)
        dlg.reset_mode_combo.setEnabled(can_run and tgt.supports_clear)
        dlg._set_status(incompat or f"Ready ({tgt.name}).")  # noqa: SLF001
    else:
        dlg.info_btn.setEnabled(False)
        dlg.probe_btn.setEnabled(False)
        dlg.reset_btn.setEnabled(False)
        dlg.reset_mode_combo.setEnabled(False)
        dlg.ltv_btn.setEnabled(has_model)
        dlg._set_status("Ready (telemetry model read-only LTV).")  # noqa: SLF001
    now_enabled = (
        dlg.info_btn.isEnabled(),
        dlg.probe_btn.isEnabled(),
        dlg.ltv_btn.isEnabled(),
        dlg.reset_btn.isEnabled(),
    )
    if preserve_status and (prev_enabled is None or now_enabled == prev_enabled):
        dlg._set_status(prev_text, prev_tip)  # noqa: SLF001
