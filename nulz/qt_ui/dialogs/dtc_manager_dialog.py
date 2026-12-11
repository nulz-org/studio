"""DtcManagerDialog: protocol-agnostic DTC read, Freeze Frame view, and confirmed Clear DTC."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Callable

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.diagnostics import (
    DiagnosticsProvider,
    DtcDescriptionCatalog,
)
from tools.can_dashboard.protocols.base import DtcEntry, ProtocolSession


class DtcManagerDialog(QDialog):
    """Protocol-agnostic DTC Manager backed by ``DiagnosticsProvider``."""

    def __init__(
        self,
        controller,
        *,
        session: ProtocolSession | None = None,
        rom_session: Any = None,
        confirm_fn: Callable[[str, str], bool] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self._explicit_session = session
        self._rom_session = rom_session
        self._confirm_fn = confirm_fn
        self._entries: list[DtcEntry] = []

        self.setWindowTitle("DTC Manager")
        self.setMinimumSize(680, 480)

        root = QVBoxLayout(self)
        root.setSpacing(8)

        # Session bar
        top = QHBoxLayout()
        top.addWidget(QLabel("Protocol Session:"))
        self.session_combo = QComboBox(self)
        self._populate_sessions()
        top.addWidget(self.session_combo, 1)

        self.pending_cb = QCheckBox("Pending (Mode 07)", self)
        self.pending_cb.setChecked(True)
        top.addWidget(self.pending_cb)

        self.permanent_cb = QCheckBox("Permanent (Mode 0A)", self)
        self.permanent_cb.setChecked(False)
        top.addWidget(self.permanent_cb)
        root.addLayout(top)

        # Action bar
        btns = QHBoxLayout()
        self.read_btn = QPushButton("Read DTCs", self)
        self.read_btn.clicked.connect(self.read_dtcs)
        btns.addWidget(self.read_btn)

        self.freeze_btn = QPushButton("Read Freeze Frame", self)
        self.freeze_btn.clicked.connect(self.read_freeze_frame)
        btns.addWidget(self.freeze_btn)

        btns.addStretch(1)

        self.clear_btn = QPushButton("Clear DTCs...", self)
        self.clear_btn.clicked.connect(self.clear_dtcs)
        btns.addWidget(self.clear_btn)
        root.addLayout(btns)

        # DTC list
        dtc_box = QGroupBox("Diagnostic Trouble Codes", self)
        dtc_lay = QVBoxLayout(dtc_box)
        self.dtc_table = QTableWidget(0, 4, self)
        self.dtc_table.setHorizontalHeaderLabels(["Code", "Status", "Raw", "Description"])
        self.dtc_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.dtc_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.dtc_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        hdr = self.dtc_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        dtc_lay.addWidget(self.dtc_table)
        root.addWidget(dtc_box, 2)

        # Freeze Frame table
        ff_box = QGroupBox("Freeze Frame Snapshot", self)
        ff_lay = QVBoxLayout(ff_box)
        self.ff_header_label = QLabel("No freeze frame loaded.", self)
        ff_lay.addWidget(self.ff_header_label)
        self.ff_table = QTableWidget(0, 3, self)
        self.ff_table.setHorizontalHeaderLabels(["Parameter", "Value", "Unit"])
        self.ff_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        ff_hdr = self.ff_table.horizontalHeader()
        ff_hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        ff_hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        ff_hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        ff_lay.addWidget(self.ff_table)
        root.addWidget(ff_box, 1)

        self.status_label = QLabel("Ready.", self)
        root.addWidget(self.status_label)

        close_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        close_box.rejected.connect(self.reject)
        root.addWidget(close_box)

        self.session_combo.currentIndexChanged.connect(self._on_session_changed)
        self._sync_controls()

    def _populate_sessions(self) -> None:
        self.session_combo.clear()
        if self._explicit_session is not None:
            self.session_combo.addItem(
                f"{self._explicit_session.protocol_id} (active)",
                self._explicit_session,
            )
        sessions = getattr(self.controller, "_protocol_sessions", {})
        for sid, entry in sessions.items():
            sess = entry[0]
            if sess is self._explicit_session:
                continue
            self.session_combo.addItem(f"{sid} ({sess.protocol_id})", sess)
        if self.session_combo.count() == 0:
            self.session_combo.addItem("No active diagnostic session", None)

    def current_session(self) -> ProtocolSession | None:
        return self.session_combo.currentData()

    def _provider(self) -> DiagnosticsProvider | None:
        sess = self.current_session()
        if sess is None:
            return None
        cat = DtcDescriptionCatalog(
            logger_def=getattr(sess, "logger_def", None)
            or getattr(self.controller, "logger_xml_definition", None),
            rom_session=self._rom_session,
        )
        return DiagnosticsProvider(sess, catalog=cat)

    @contextmanager
    def _busy(self):
        self.read_btn.setEnabled(False)
        self.freeze_btn.setEnabled(False)
        self.clear_btn.setEnabled(False)
        app = QApplication.instance()
        if app is not None:
            QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            yield
        finally:
            if app is not None:
                QApplication.restoreOverrideCursor()
            self._sync_controls()

    def _on_session_changed(self) -> None:
        self._entries.clear()
        self.dtc_table.setRowCount(0)
        self.ff_table.setRowCount(0)
        self.ff_header_label.setText("No freeze frame loaded.")
        self._sync_controls()

    def _sync_controls(self) -> None:
        sess = self.current_session()
        has_sess = sess is not None
        conn = getattr(sess, "connection", None) if has_sess else None
        cfg = getattr(conn, "config", None) if conn is not None else None
        listen_only = bool(getattr(cfg, "listen_only", True)) if has_sess else True
        is_open = bool(getattr(sess, "is_open", False) and getattr(conn, "is_open", False)) if has_sess else False
        can_tx = has_sess and is_open and not listen_only
        self.read_btn.setEnabled(can_tx)
        self.freeze_btn.setEnabled(can_tx)
        self.clear_btn.setEnabled(can_tx)
        if not has_sess:
            self.status_label.setText(
                "No diagnostic protocol session attached (OBD-II / UDS / Nissan NCS / SSM2)."
            )
        elif not is_open:
            self.status_label.setText("Selected diagnostic session is closed.")
        elif listen_only:
            self.status_label.setText("Session is in listen-only mode; active diagnostic requests disabled.")
        else:
            self.status_label.setText(f"Ready ({sess.protocol_id}).")

    def _ask_confirmation(self, title: str, message: str) -> bool:
        if self._confirm_fn is not None:
            return bool(self._confirm_fn(title, message))
        ans = QMessageBox.warning(
            self,
            title,
            message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return ans == QMessageBox.StandardButton.Yes

    def read_dtcs(self) -> list[DtcEntry]:
        prov = self._provider()
        if prov is None:
            self.status_label.setText("No active diagnostic session.")
            return []
        try:
            with self._busy():
                entries = prov.read_dtcs(
                    include_pending=self.pending_cb.isChecked(),
                    include_permanent=self.permanent_cb.isChecked(),
                )
        except Exception as exc:
            self.status_label.setText(f"Read DTCs failed: {exc}")
            return []
        self._entries = list(entries)
        self.dtc_table.setRowCount(len(entries))
        status_colors = {
            "confirmed": QColor("#ef4444"),
            "active": QColor("#ef4444"),
            "pending": QColor("#f59e0b"),
            "permanent": QColor("#f97316"),
        }
        from tools.can_dashboard.protocols.base import decode_j2012_dtc

        for row, entry in enumerate(entries):
            code_item = QTableWidgetItem(entry.code)
            st_item = QTableWidgetItem(entry.status.upper())
            col = status_colors.get(entry.status.lower())
            if col is not None:
                st_item.setForeground(col)
            raw_int = int(entry.raw_code)
            is_24bit = (
                raw_int > 0xFFFF
                or prov.protocol_id in ("uds", "ssm")
                or "-" in (entry.code or "")
                or (
                    prov.protocol_id == "nissan_ncs"
                    and raw_int > 0
                    and decode_j2012_dtc(raw_int) != (entry.code or "").strip().upper()
                )
            )
            raw_item = QTableWidgetItem(
                f"0x{raw_int:06X}" if is_24bit else f"0x{raw_int:04X}"
            )
            desc_item = QTableWidgetItem(entry.description)
            self.dtc_table.setItem(row, 0, code_item)
            self.dtc_table.setItem(row, 1, st_item)
            self.dtc_table.setItem(row, 2, raw_item)
            self.dtc_table.setItem(row, 3, desc_item)
        if entries:
            self.dtc_table.selectRow(0)
            self.status_label.setText(f"Read {len(entries)} DTC(s) via {prov.protocol_id}.")
        else:
            self.status_label.setText(f"No DTCs stored ({prov.protocol_id}).")
        return list(entries)

    def read_freeze_frame(self) -> None:
        prov = self._provider()
        if prov is None:
            self.status_label.setText("No active diagnostic session.")
            return
        selected: DtcEntry | None = None
        row = self.dtc_table.currentRow()
        if 0 <= row < len(self._entries):
            selected = self._entries[row]
        try:
            with self._busy():
                snap = prov.read_freeze_frame(dtc_entry=selected)
        except Exception as exc:
            self.status_label.setText(f"Read Freeze Frame failed: {exc}")
            return
        header = f"Freeze Frame ({snap.protocol_id})"
        if snap.dtc_code:
            header += f" - DTC {snap.dtc_code}"
        if snap.note:
            header += f": {snap.note}"
        self.ff_header_label.setText(header)
        self.ff_table.setRowCount(len(snap.fields))
        for idx, f in enumerate(snap.fields):
            val_txt = f"{f.value:.3f}" if isinstance(f.value, float) else str(f.value)
            self.ff_table.setItem(idx, 0, QTableWidgetItem(f.name))
            self.ff_table.setItem(idx, 1, QTableWidgetItem(val_txt))
            self.ff_table.setItem(idx, 2, QTableWidgetItem(f.unit))
        self.status_label.setText(header)

    def clear_dtcs(self) -> bool:
        prov = self._provider()
        if prov is None:
            self.status_label.setText("No active diagnostic session.")
            return False
        ok = self._ask_confirmation(
            "Confirm Clear DTCs",
            f"Clear all stored/pending DTCs and freeze frames on ECU ({prov.protocol_id})?\n\n"
            "This mutates ECU diagnostic state and may also reset learned fuel trims and readiness monitors.",
        )
        if not ok:
            self.status_label.setText("Clear DTCs cancelled by operator.")
            return False
        try:
            with self._busy():
                prov.clear_dtcs(confirmed=True)
        except Exception as exc:
            self.status_label.setText(f"Clear DTCs failed: {exc}")
            return False
        self._entries.clear()
        self.dtc_table.setRowCount(0)
        self.ff_table.setRowCount(0)
        self.ff_header_label.setText("Freeze frame cleared.")
        self.status_label.setText(f"DTCs cleared via {prov.protocol_id}.")
        return True
