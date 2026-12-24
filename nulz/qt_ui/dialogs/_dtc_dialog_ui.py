"""UI construction, table rendering, and state sync helpers for DtcManagerDialog."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialogButtonBox,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from nulz.diagnostics import DiagnosticTargetSpec, FreezeFrameSnapshot, format_target_tooltip
from nulz.protocols.base import DtcEntry, ProtocolSession, decode_j2012_dtc
from nulz.qt_ui.dialogs._dialog_e2e import attach_dtc_e2e_ids

if TYPE_CHECKING:
    from collections.abc import Mapping

    from nulz.qt_ui.dialogs.dtc_manager_dialog import DtcManagerDialog

_ALL_TARGETS_SENTINEL = "__all_compatible_targets__"

_STATUS_COLORS: dict[str, str] = {
    "confirmed": "#ef4444",
    "active": "#ef4444",
    "current": "#ef4444",
    "pending": "#f59e0b",
    "past": "#f59e0b",
    "permanent": "#f97316",
}


def _opt_int(options: Mapping[str, object] | None, key: str, default: int = -1) -> int:
    if options is None or not options:
        return default
    raw = options.get(key)
    if raw is None:
        return default
    try:
        if isinstance(raw, str):
            return int(raw, 0)
        if isinstance(raw, (int, float)):
            return int(raw)
    except (TypeError, ValueError):
        return default
    return default


def _transport_kind_for(provider_id: str, interface: str) -> str:
    pid = (provider_id or "").strip().lower()
    iface = (interface or "").strip().lower()
    if pid == "serial-kline" or iface in {"kline", "iso9141", "iso14230"}:
        return "kline"
    if pid in {"python-can", "gs_usb", "j2534", "sm2"} or iface in {
        "can",
        "iso15765",
        "pcan",
        "socketcan",
        "slcan",
        "kvaser",
        "vector",
        "virtual",
    }:
        return "can"
    return ""


@dataclass(frozen=True)
class _AdapterSnapshot:
    """Immutable adapter configuration passed to background DTC worker threads."""

    provider_id: str
    interface: str
    channel: str
    bitrate: int
    reset_channel: bool
    transport_options: dict[str, object] = field(default_factory=dict)


class _DtcWorkerSignals(QObject):
    """Unparented signal bridge carrying background DTC worker updates to the Qt GUI thread."""

    progress = Signal(int, str)
    read_finished = Signal(int, object, str, str, str)
    freeze_finished = Signal(int, object, str, str)
    clear_finished = Signal(int, bool, str, str, str)


def _build_dtc_table_box(dlg: DtcManagerDialog) -> QGroupBox:
    dtc_box = QGroupBox("Diagnostic Trouble Codes", dlg)
    dtc_lay = QVBoxLayout(dtc_box)
    dlg.dtc_table = QTableWidget(0, 4, dlg)
    dlg.dtc_table.setHorizontalHeaderLabels(["Module", "Code", "Status", "Description"])
    dlg.dtc_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    dlg.dtc_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    dlg.dtc_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
    hdr = dlg.dtc_table.horizontalHeader()
    hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
    hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
    hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
    hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
    dtc_lay.addWidget(dlg.dtc_table)
    return dtc_box


def _build_freeze_frame_box(dlg: DtcManagerDialog) -> QGroupBox:
    ff_box = QGroupBox("Freeze Frame Snapshot", dlg)
    ff_lay = QVBoxLayout(ff_box)
    dlg.ff_header_label = QLabel("No freeze frame loaded.", dlg)
    ff_lay.addWidget(dlg.ff_header_label)
    dlg.ff_table = QTableWidget(0, 3, dlg)
    dlg.ff_table.setHorizontalHeaderLabels(["Parameter", "Value", "Unit"])
    dlg.ff_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    ff_hdr = dlg.ff_table.horizontalHeader()
    ff_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    ff_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
    ff_hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
    ff_lay.addWidget(dlg.ff_table)
    return ff_box


def build_dtc_dialog_ui(dlg: DtcManagerDialog) -> None:
    root = QVBoxLayout(dlg)
    root.setSpacing(8)

    conn_row = QHBoxLayout()
    dlg.adapter_label = QLabel("", dlg)
    dlg.adapter_label.setProperty("role", "muted")
    conn_row.addWidget(dlg.adapter_label, 1)
    dlg.connection_btn = QPushButton("Connection...", dlg)
    dlg.connection_btn.clicked.connect(dlg._open_connection_settings)  # noqa: SLF001
    conn_row.addWidget(dlg.connection_btn)
    dlg._conn_bar_widgets = (dlg.adapter_label, dlg.connection_btn)  # noqa: SLF001
    if dlg._transport_registry is None and dlg._connection_factory is None:  # noqa: SLF001
        for w in dlg._conn_bar_widgets:  # noqa: SLF001
            w.hide()
    else:
        if dlg._on_open_connection_settings is None:  # noqa: SLF001
            dlg.connection_btn.hide()
        root.addLayout(conn_row)

    top = QHBoxLayout()
    top.addWidget(QLabel("Target / Module:"))
    dlg.session_combo = QComboBox(dlg)
    top.addWidget(dlg.session_combo, 1)

    dlg.pending_cb = QCheckBox("Include pending", dlg)
    dlg.pending_cb.setChecked(True)
    dlg.pending_cb.setToolTip(
        "Include unconfirmed (pending) faults detected in the current or last drive cycle."
    )
    top.addWidget(dlg.pending_cb)

    dlg.permanent_cb = QCheckBox("Include permanent", dlg)
    dlg.permanent_cb.setChecked(False)
    dlg.permanent_cb.setToolTip(
        "Include emissions-related permanent faults that remain stored "
        "after clearing until ECU self-tests pass."
    )
    top.addWidget(dlg.permanent_cb)
    root.addLayout(top)

    btns = QHBoxLayout()
    dlg.read_btn = QPushButton("Read DTCs", dlg)
    dlg.read_btn.clicked.connect(dlg._on_read_clicked)  # noqa: SLF001
    btns.addWidget(dlg.read_btn)

    dlg.freeze_btn = QPushButton("Read Freeze Frame", dlg)
    dlg.freeze_btn.clicked.connect(dlg._on_freeze_clicked)  # noqa: SLF001
    btns.addWidget(dlg.freeze_btn)
    btns.addStretch(1)

    dlg.clear_btn = QPushButton("Clear DTCs...", dlg)
    dlg.clear_btn.clicked.connect(dlg._on_clear_clicked)  # noqa: SLF001
    btns.addWidget(dlg.clear_btn)
    root.addLayout(btns)

    root.addWidget(_build_dtc_table_box(dlg), 2)
    root.addWidget(_build_freeze_frame_box(dlg), 1)

    dlg.status_label = QLabel("Ready.", dlg)
    dlg.status_label.setWordWrap(True)
    root.addWidget(dlg.status_label)

    close_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, dlg)
    close_box.rejected.connect(dlg.reject)
    root.addWidget(close_box)
    attach_dtc_e2e_ids(dlg)


def populate_dtc_table(
    dlg: DtcManagerDialog,
    rows: list[tuple[str, str, DtcEntry]],
) -> None:
    dlg._entries = [(mod, entry) for mod, _proto_id, entry in rows]  # noqa: SLF001
    dlg.dtc_table.setRowCount(len(rows))
    for row, (module_name, proto_id, entry) in enumerate(rows):
        mod_item = QTableWidgetItem(module_name)
        code_item = QTableWidgetItem(entry.code)
        st_item = QTableWidgetItem(entry.status.upper())
        col_hex = _STATUS_COLORS.get(entry.status.lower())
        if col_hex is not None:
            st_item.setForeground(QColor(col_hex))
        raw_int = int(entry.raw_code)
        is_24bit = (
            raw_int > 0xFFFF
            or proto_id in {"uds", "ssm"}
            or "-" in (entry.code or "")
            or (raw_int > 0 and decode_j2012_dtc(raw_int) != (entry.code or "").strip().upper())
        )
        raw_hex = f"0x{raw_int:06X}" if is_24bit else f"0x{raw_int:04X}"
        code_item.setToolTip(f"Raw DTC: {raw_hex}")
        if entry.status_byte is not None:
            st_item.setToolTip(f"Status byte: 0x{int(entry.status_byte):02X}")
        desc_item = QTableWidgetItem(entry.description)
        dlg.dtc_table.setItem(row, 0, mod_item)
        dlg.dtc_table.setItem(row, 1, code_item)
        dlg.dtc_table.setItem(row, 2, st_item)
        dlg.dtc_table.setItem(row, 3, desc_item)
    if rows:
        dlg.dtc_table.selectRow(0)


def render_freeze_frame(dlg: DtcManagerDialog, snap: FreezeFrameSnapshot) -> None:
    header = f"Freeze Frame ({snap.protocol_id})"
    if snap.dtc_code is not None and snap.dtc_code:
        header += f" - DTC {snap.dtc_code}"
    if snap.note:
        header += f": {snap.note}"
    dlg.ff_header_label.setText(header)
    dlg.ff_table.setRowCount(len(snap.fields))
    for idx, f in enumerate(snap.fields):
        val_txt = f"{f.value:.3f}" if isinstance(f.value, float) else str(f.value)
        dlg.ff_table.setItem(idx, 0, QTableWidgetItem(f.name))
        dlg.ff_table.setItem(idx, 1, QTableWidgetItem(val_txt))
        dlg.ff_table.setItem(idx, 2, QTableWidgetItem(f.unit))
    dlg._set_status(header)  # noqa: SLF001


def _set_obd_checkboxes(dlg: DtcManagerDialog, *, visible: bool) -> None:
    dlg.pending_cb.setVisible(visible)
    dlg.permanent_cb.setVisible(visible)
    dlg.pending_cb.setEnabled(visible)
    dlg.permanent_cb.setEnabled(visible)


def _sync_session_controls(dlg: DtcManagerDialog, sess: ProtocolSession) -> None:
    conn = getattr(sess, "connection", None)
    cfg = getattr(conn, "config", None)
    listen_only = bool(getattr(cfg, "listen_only", True))
    is_open = bool(getattr(sess, "is_open", False) and getattr(conn, "is_open", False))
    can_tx = is_open and not listen_only
    dlg.read_btn.setEnabled(can_tx)
    dlg.freeze_btn.setEnabled(can_tx)
    dlg.freeze_btn.setToolTip(
        "Read sensor snapshot captured when the selected fault code was stored."
        if can_tx
        else "Requires an open active diagnostic session."
    )
    dlg.clear_btn.setEnabled(can_tx)
    is_obd = (sess.protocol_id or "").strip().lower() == "obd2"
    _set_obd_checkboxes(dlg, visible=is_obd)
    dlg.session_combo.setToolTip(f"Active diagnostic session ({sess.protocol_id}).")
    if not is_open:
        dlg._set_status("Selected diagnostic session is closed.")  # noqa: SLF001
    elif listen_only:
        dlg._set_status(  # noqa: SLF001
            "Session is in listen-only mode; active diagnostic requests disabled."
        )
    else:
        dlg._set_status(f"Ready ({sess.protocol_id}).")  # noqa: SLF001


def _sync_scan_all_controls(dlg: DtcManagerDialog) -> None:
    compat = dlg._compatible_targets_for_scan()  # noqa: SLF001
    can_scan = bool(compat)
    dlg.read_btn.setEnabled(can_scan)
    dlg.freeze_btn.setEnabled(False)
    dlg.freeze_btn.setToolTip(
        "Select a single module that supports Freeze Frame to read a snapshot."
    )
    dlg.clear_btn.setEnabled(False)
    has_obd = any(t.protocol_id.strip().lower() == "obd2" for t in compat)
    _set_obd_checkboxes(dlg, visible=has_obd)
    dlg.session_combo.setToolTip(
        f"Scan {len(compat)} compatible vehicle module(s) on the current bus."
        if can_scan
        else "No compatible modules available for the current adapter."
    )
    if can_scan:
        dlg._set_status(  # noqa: SLF001
            f"Ready to scan {len(compat)} compatible module(s). "
            "Select a single module to clear DTCs."
        )
    else:
        dlg._set_status("No compatible modules available for the current adapter.")  # noqa: SLF001


def _sync_target_controls(dlg: DtcManagerDialog, tgt: DiagnosticTargetSpec) -> None:
    reason = dlg._target_compatibility_reason(tgt)  # noqa: SLF001
    ok = not reason
    dlg.read_btn.setEnabled(ok)
    supports_ff = bool(tgt.supports_freeze_frame)
    dlg.freeze_btn.setEnabled(ok and supports_ff)
    if not supports_ff:
        dlg.freeze_btn.setToolTip(f"Freeze Frame snapshot is not supported by {tgt.name}.")
    elif not ok:
        dlg.freeze_btn.setToolTip(reason)
    else:
        dlg.freeze_btn.setToolTip(
            "Read sensor snapshot captured when the selected fault code was stored."
        )
    dlg.clear_btn.setEnabled(ok and bool(tgt.supports_clear))
    _set_obd_checkboxes(dlg, visible=(tgt.protocol_id.strip().lower() == "obd2"))
    tip = format_target_tooltip(tgt)
    dlg.session_combo.setToolTip(tip)
    if reason:
        dlg._set_status(f"{tgt.name}: {reason}", tip)  # noqa: SLF001
    else:
        desc = f" \u2013 {tgt.description}" if tgt.description else ""
        dlg._set_status(f"Ready{desc}", tip)  # noqa: SLF001


def sync_dtc_controls(dlg: DtcManagerDialog) -> None:
    if dlg._worker_busy:  # noqa: SLF001
        return
    sess = dlg.current_session()
    if sess is not None:
        _sync_session_controls(dlg, sess)
        return
    if dlg.is_scan_all_selected():
        _sync_scan_all_controls(dlg)
        return
    tgt = dlg.current_target()
    if tgt is not None:
        _sync_target_controls(dlg, tgt)
        return
    dlg.read_btn.setEnabled(False)
    dlg.freeze_btn.setEnabled(False)
    dlg.freeze_btn.setToolTip("No diagnostic module selected.")
    dlg.clear_btn.setEnabled(False)
    _set_obd_checkboxes(dlg, visible=False)
    dlg.session_combo.setToolTip("")
    dlg._set_status(  # noqa: SLF001
        "No diagnostic protocol session attached (OBD-II / UDS / plugin diagnostic protocol)."
    )
