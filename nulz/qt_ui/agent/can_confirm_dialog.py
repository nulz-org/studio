"""Operator confirmation dialog for CAN bus transmit and active/ACK connection actions."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nulz.mcp.bridge import (
    CanTxApprovalDecision,
    CanTxConfirmationRequest,
)
from nulz.qt_ui.ui_ids import set_ui_ids


class CanTxConfirmDialog(QDialog):
    """Modal confirmation dialog shown before transmitting CAN frames from MCP."""

    def __init__(
        self,
        request: CanTxConfirmationRequest,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.request = request
        self._decision = CanTxApprovalDecision(decision="deny", note="Cancelled by operator")

        self.setWindowTitle("Confirm CAN Bus Transmit")
        self.setModal(True)
        self.resize(660, 420)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        title = QLabel(f"CAN Bus Action: {request.action}")
        title.setStyleSheet("font-size: 14px; font-weight: 700;")
        root.addWidget(title)

        mode_text = "active/ACK" if request.ack_mode else "listen-only"
        meta = QLabel(
            f"Interface: {request.interface}  |  Bitrate: {request.bitrate} bit/s  |  "
            f"Mode: {mode_text}"
        )
        meta.setStyleSheet("font-family: monospace; font-size: 11px;")
        root.addWidget(meta)

        rationale_lbl = QLabel(f"Rationale: {request.rationale}")
        rationale_lbl.setWordWrap(True)
        root.addWidget(rationale_lbl)

        self.warning_banner = self._build_warning_banner(request)
        if self.warning_banner is not None:
            root.addWidget(self.warning_banner)

        self.table = self._build_frames_table(request)
        root.addWidget(self.table, 1)
        root.addLayout(self._build_buttons(request))
        set_ui_ids(
            (
                (self, "dialog.can_confirm"),
                (self.table, "dialog.can_confirm.table"),
                (self.deny_btn, "dialog.can_confirm.deny_btn"),
                (self.approve_once_btn, "dialog.can_confirm.approve_once_btn"),
                (self.approve_session_btn, "dialog.can_confirm.approve_session_btn"),
            )
        )

    def _build_warning_banner(self, request: CanTxConfirmationRequest) -> QFrame | None:
        if not request.dangerous_sids:
            return None
        banner = QFrame(self)
        banner.setObjectName("CanTxDangerBanner")
        banner.setStyleSheet(
            "background-color: #4a1717; color: #ffd4d4; "
            "border: 1px solid #d9534f; border-radius: 4px; padding: 8px;"
        )
        b_layout = QVBoxLayout(banner)
        b_layout.setContentsMargins(8, 6, 8, 6)
        details = ", ".join(
            f"0x{cid:X} SID 0x{sid:02X} ({name})" for cid, sid, name in request.dangerous_sids
        )
        warn_lbl = QLabel(
            f"WARNING: Sensitive ECU diagnostic/programming service detected: {details}. "
            "Session-level auto-approval is disabled for this request."
        )
        warn_lbl.setWordWrap(True)
        warn_lbl.setStyleSheet("font-weight: 600; color: #ffd4d4; border: none;")
        b_layout.addWidget(warn_lbl)
        return banner

    def _build_frames_table(self, request: CanTxConfirmationRequest) -> QTableWidget:
        table = QTableWidget(len(request.frames), 5, self)
        table.setHorizontalHeaderLabels(["#", "CAN ID", "Flags", "DLC", "Data (Hex)"])
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        table.verticalHeader().setVisible(False)
        header = table.horizontalHeader()
        for col in range(4):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)

        for row_idx, frame in enumerate(request.frames):
            flags = ["EXT" if frame.is_extended_id else "STD"]
            if frame.is_remote_frame:
                flags.append("RTR")
            if frame.delay_ms > 0:
                flags.append(f"+{frame.delay_ms:g}ms")
            cells = [
                str(row_idx + 1),
                frame.id_hex(),
                " ".join(flags),
                str(len(frame.data)),
                frame.data_hex() or "(empty)",
            ]
            for col_idx, text in enumerate(cells):
                item = QTableWidgetItem(text)
                item.setTextAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
                table.setItem(row_idx, col_idx, item)
        if not request.frames:
            table.hide()
        return table

    def _build_buttons(self, request: CanTxConfirmationRequest) -> QHBoxLayout:
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch(1)

        self.deny_btn = QPushButton("Deny", self)
        self.deny_btn.setDefault(True)
        self.deny_btn.clicked.connect(self._on_deny)
        btn_row.addWidget(self.deny_btn)

        self.approve_once_btn = QPushButton("Approve && Send Once", self)
        self.approve_once_btn.clicked.connect(self._on_approve_once)
        btn_row.addWidget(self.approve_once_btn)

        self.approve_session_btn = QPushButton("Allow TX ID(s) in Session", self)
        can_grant = (
            request.kind == "send_frames"
            and request.allow_session_grant
            and not request.dangerous_sids
            and bool(request.tx_ids)
        )
        self.approve_session_btn.setEnabled(can_grant)
        if not can_grant:
            self.approve_session_btn.setToolTip(
                "Disabled for sensitive services or connection-mode changes."
            )
        self.approve_session_btn.clicked.connect(self._on_approve_session)
        btn_row.addWidget(self.approve_session_btn)
        return btn_row

    def _on_deny(self) -> None:
        self._decision = CanTxApprovalDecision(decision="deny", note="Denied by operator")
        self.reject()

    def _on_approve_once(self) -> None:
        self._decision = CanTxApprovalDecision(
            decision="approve_once", note="Approved once via confirmation dialog"
        )
        self.accept()

    def _on_approve_session(self) -> None:
        self._decision = CanTxApprovalDecision(
            decision="approve_session_ids",
            note="Approved and granted TX IDs for this session",
        )
        self.accept()

    def decision(self) -> CanTxApprovalDecision:
        return self._decision
