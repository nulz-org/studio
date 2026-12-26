"""EcuToolsDialog: ECU identification, Learning Table Values (LTV) grid, and confirmed ECU Reset."""

from __future__ import annotations

import math
from contextlib import contextmanager
from typing import TYPE_CHECKING, cast

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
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

from nulz import analytics as dashboard_analytics
from nulz.diagnostics import (
    EcuToolsProvider,
    LearningTableSnapshot,
    SsmLtvProfile,
)
from nulz.qt_ui.theme import configure_form_layout
from nulz.qt_ui.ui_ids import set_ui_ids

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    from nulz.protocols.base import ProtocolSession


class EcuToolsDialog(QDialog):
    """ECU Identification, Learning Table Values (LTV) viewer, and confirmed ECU Reset dialog."""

    def __init__(
        self,
        controller: object,
        *,
        session: ProtocolSession | None = None,
        ssm_profile: SsmLtvProfile | None = None,
        confirm_fn: Callable[[str, str], bool] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.controller = controller
        self._explicit_session = session
        self._ssm_profile = ssm_profile
        self._confirm_fn = confirm_fn
        self._last_ltv: LearningTableSnapshot | None = None

        self.setWindowTitle("ECU Tools & Learning Table View (LTV)")
        self.setMinimumSize(720, 560)

        root = QVBoxLayout(self)
        root.setSpacing(8)
        root.addLayout(self._build_session_bar())
        root.addWidget(self._build_identity_box())
        root.addWidget(self._build_trims_box(), 1)
        root.addWidget(self._build_grid_box(), 1)
        root.addWidget(self._build_reset_box())

        self.status_label = QLabel("Ready.", self)
        root.addWidget(self.status_label)

        close_box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        close_box.rejected.connect(self.reject)
        root.addWidget(close_box)

        self.session_combo.currentIndexChanged.connect(self._on_session_changed)
        set_ui_ids(
            [
                (self, "dialog.ecu_tools"),
                (self.session_combo, "dialog.ecu_tools.session"),
                (self.info_btn, "dialog.ecu_tools.info_btn"),
                (self.ltv_btn, "dialog.ecu_tools.ltv_btn"),
                (self.trims_table, "dialog.ecu_tools.trims_table"),
                (self.grid_table, "dialog.ecu_tools.grid_table"),
                (self.reset_mode_combo, "dialog.ecu_tools.reset_mode"),
                (self.reset_btn, "dialog.ecu_tools.reset_btn"),
                (self.status_label, "dialog.ecu_tools.status"),
            ]
        )
        self._sync_controls()

    def _build_session_bar(self) -> QHBoxLayout:
        top = QHBoxLayout()
        top.addWidget(QLabel("Protocol Session:"))
        self.session_combo = QComboBox(self)
        self._populate_sessions()
        top.addWidget(self.session_combo, 1)

        self.info_btn = QPushButton("Read ECU Info", self)
        self.info_btn.clicked.connect(self.read_ecu_info)
        top.addWidget(self.info_btn)

        self.ltv_btn = QPushButton("Refresh LTV", self)
        self.ltv_btn.clicked.connect(self.refresh_ltv)
        top.addWidget(self.ltv_btn)
        return top

    def _build_identity_box(self) -> QGroupBox:
        id_box = QGroupBox("ECU Identification", self)
        id_form = configure_form_layout(QFormLayout(id_box), spacing=6)
        self.vin_label = QLabel("--", self)
        self.cal_label = QLabel("--", self)
        self.ecu_id_label = QLabel("--", self)
        self.part_label = QLabel("--", self)
        id_form.addRow("VIN:", self.vin_label)
        id_form.addRow("Calibration ID / CVN:", self.cal_label)
        id_form.addRow("ECU ID:", self.ecu_id_label)
        id_form.addRow("Part Number:", self.part_label)
        return id_box

    def _build_trims_box(self) -> QGroupBox:
        ltv_box = QGroupBox("Learning Table Values (A/F Learning & Trims)", self)
        ltv_lay = QVBoxLayout(ltv_box)
        self.trims_table = QTableWidget(0, 3, self)
        self.trims_table.setHorizontalHeaderLabels(["Parameter / Band", "Range / Scope", "Value"])
        self.trims_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        th = self.trims_table.horizontalHeader()
        th.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        th.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        th.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        ltv_lay.addWidget(self.trims_table)
        return ltv_box

    def _build_grid_box(self) -> QGroupBox:
        grid_box = QGroupBox("Fine Learning Knock Correction Grid", self)
        grid_lay = QVBoxLayout(grid_box)
        self.grid_table = QTableWidget(0, 0, self)
        self.grid_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        grid_lay.addWidget(self.grid_table)
        return grid_box

    def _build_reset_box(self) -> QGroupBox:
        reset_box = QGroupBox("ECU Reset / Learned Value Reset", self)
        reset_lay = QHBoxLayout(reset_box)
        self.reset_mode_combo = QComboBox(self)
        self.reset_mode_combo.addItem("Clear Learned Values / IAM / Fuel Trims", "learned")
        self.reset_mode_combo.addItem("ECU Hard Reset (UDS 0x11 0x01)", "hard")
        self.reset_mode_combo.addItem("ECU Soft Reset (UDS 0x11 0x03)", "soft")
        reset_lay.addWidget(self.reset_mode_combo, 1)

        self.reset_btn = QPushButton("Execute Reset...", self)
        self.reset_btn.clicked.connect(self.execute_reset)
        reset_lay.addWidget(self.reset_btn)
        return reset_box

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
            self.session_combo.addItem("Live / Replay Telemetry Model (read-only LTV)", None)

    def current_session(self) -> ProtocolSession | None:
        return cast("ProtocolSession | None", self.session_combo.currentData())

    def _provider(self) -> EcuToolsProvider:
        return EcuToolsProvider(self.current_session())

    @contextmanager
    def _busy(self) -> Generator[None, None, None]:
        self.info_btn.setEnabled(False)
        self.ltv_btn.setEnabled(False)
        self.reset_btn.setEnabled(False)
        self.reset_mode_combo.setEnabled(False)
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
        self.vin_label.setText("--")
        self.cal_label.setText("--")
        self.ecu_id_label.setText("--")
        self.part_label.setText("--")
        self._last_ltv = None
        self.trims_table.setRowCount(0)
        self.grid_table.setRowCount(0)
        self.grid_table.setColumnCount(0)
        self._sync_controls()

    def _sync_controls(self) -> None:
        sess = self.current_session()
        has_sess = sess is not None
        conn = getattr(sess, "connection", None) if has_sess else None
        cfg = getattr(conn, "config", None) if conn is not None else None
        listen_only = bool(getattr(cfg, "listen_only", True)) if has_sess else True
        is_open = (
            bool(getattr(sess, "is_open", False) and getattr(conn, "is_open", False))
            if has_sess
            else False
        )
        has_model = getattr(self.controller, "model", None) is not None
        can_tx = has_sess and is_open and not listen_only
        supports_uds_reset = bool(
            has_sess
            and (
                getattr(sess, "protocol_id", "") == "uds"
                or bool(getattr(sess, "supports_ecu_reset", False))
            )
        )
        prev_mode = str(self.reset_mode_combo.currentData() or "learned")
        desired_modes: list[tuple[str, str]] = [
            ("Clear Learned Values / IAM / Fuel Trims", "learned")
        ]
        if supports_uds_reset:
            desired_modes.append(("ECU Hard Reset (UDS 0x11 0x01)", "hard"))
            desired_modes.append(("ECU Soft Reset (UDS 0x11 0x03)", "soft"))
        existing_modes = [
            (self.reset_mode_combo.itemText(i), str(self.reset_mode_combo.itemData(i) or ""))
            for i in range(self.reset_mode_combo.count())
        ]
        if existing_modes != desired_modes:
            with QSignalBlocker(self.reset_mode_combo):
                self.reset_mode_combo.clear()
                for lbl, key in desired_modes:
                    self.reset_mode_combo.addItem(lbl, key)
                idx = self.reset_mode_combo.findData(prev_mode)
                self.reset_mode_combo.setCurrentIndex(max(idx, 0))
        self.info_btn.setEnabled(can_tx)
        self.reset_btn.setEnabled(can_tx)
        self.reset_mode_combo.setEnabled(can_tx)
        self.ltv_btn.setEnabled(can_tx or has_model)
        if has_sess and not is_open:
            if has_model:
                self.status_label.setText(
                    "Selected diagnostic session is closed; "
                    "active ECU Info / Reset disabled (LTV reads live model)."
                )
            else:
                self.status_label.setText("Selected diagnostic session is closed.")
        elif has_sess and listen_only:
            self.status_label.setText(
                "Session is in listen-only mode; "
                "active ECU Info / Reset disabled (LTV reads live model)."
            )
        elif has_sess:
            self.status_label.setText(f"Ready ({sess.protocol_id}).")
        else:
            self.status_label.setText("Ready (telemetry model read-only LTV).")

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

    def read_ecu_info(self) -> None:
        prov = self._provider()
        try:
            with self._busy():
                info = prov.read_ecu_info()
        except Exception as exc:  # noqa: BLE001
            dashboard_analytics.track(
                "ecu_tools_action", {"action": "read_id", "outcome": "failed"}
            )
            self.status_label.setText(f"Read ECU Info failed: {exc}")
            return
        dashboard_analytics.track("ecu_tools_action", {"action": "read_id", "outcome": "ok"})
        self.vin_label.setText(info.vin or "--")
        cal_txt = info.cal_id or "--"
        if info.cvn:
            cal_txt = f"{cal_txt}  (CVN: {info.cvn})"
        self.cal_label.setText(cal_txt)
        self.ecu_id_label.setText(info.ecu_id or "--")
        self.part_label.setText(info.part_number or "--")
        self.status_label.setText(f"ECU identification loaded ({info.protocol_id}).")

    def refresh_ltv(self) -> LearningTableSnapshot | None:
        prov = self._provider()
        try:
            with self._busy():
                snap = prov.read_learning_table_values(
                    ssm_profile=self._ssm_profile,
                    model=getattr(self.controller, "model", None),
                )
        except Exception as exc:  # noqa: BLE001
            dashboard_analytics.track(
                "ecu_tools_action", {"action": "read_ltv", "outcome": "failed"}
            )
            self.status_label.setText(f"Refresh LTV failed: {exc}")
            return None
        dashboard_analytics.track("ecu_tools_action", {"action": "read_ltv", "outcome": "ok"})
        self._last_ltv = snap
        self._populate_trims_table(snap)
        self._populate_knock_grid(snap)
        self.status_label.setText(snap.note or f"LTV updated ({snap.protocol_id}).")
        return snap

    def _populate_trims_table(self, snap: LearningTableSnapshot) -> None:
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

        self.trims_table.setRowCount(len(rows))
        for idx, (col0, col1, col2) in enumerate(rows):
            self.trims_table.setItem(idx, 0, QTableWidgetItem(col0))
            self.trims_table.setItem(idx, 1, QTableWidgetItem(col1))
            self.trims_table.setItem(idx, 2, QTableWidgetItem(col2))

    def _populate_knock_grid(self, snap: LearningTableSnapshot) -> None:
        grid = snap.knock_grid
        if grid is None or not grid.values:
            self.grid_table.setRowCount(0)
            self.grid_table.setColumnCount(0)
            return
        n_rows = len(grid.values)
        n_cols = len(grid.values[0])
        self.grid_table.setRowCount(n_rows)
        self.grid_table.setColumnCount(n_cols)
        self.grid_table.setHorizontalHeaderLabels([f"{x:g}" for x in grid.x_breakpoints])
        self.grid_table.setVerticalHeaderLabels([f"{y:g}" for y in grid.y_breakpoints])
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
                self.grid_table.setItem(r, c, item)

    def execute_reset(self) -> bool:
        prov = self._provider()
        if prov.session is None:
            self.status_label.setText("No active diagnostic session.")
            return False
        mode = str(self.reset_mode_combo.currentData() or "learned")
        mode_label = self.reset_mode_combo.currentText()
        ok = self._ask_confirmation(
            "Confirm ECU Reset",
            f"Execute '{mode_label}' on ECU ({prov.session.protocol_id})?\n\n"
            "WARNING: Ensure ignition is ON with engine OFF. Learned fuel trims, IAM, "
            "and diagnostic readiness monitors may be erased.",
        )
        if not ok:
            self.status_label.setText("ECU Reset cancelled by operator.")
            return False
        reset_action = "learned_reset" if mode == "learned" else "ecu_reset"
        try:
            with self._busy():
                detail = prov.reset_ecu(mode=mode, confirmed=True)
        except Exception as exc:  # noqa: BLE001
            dashboard_analytics.track(
                "ecu_tools_action", {"action": reset_action, "outcome": "failed"}
            )
            self.status_label.setText(f"ECU Reset failed: {exc}")
            return False
        dashboard_analytics.track("ecu_tools_action", {"action": reset_action, "outcome": "ok"})
        self.status_label.setText(detail)
        return True
