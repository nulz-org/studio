"""Inline CAN TX confirmation card rendered inside AgentChatDock during agent turns."""

from __future__ import annotations

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from nulz.mcp.bridge import (
    CanTxApprovalDecision,
    CanTxConfirmationRequest,
)
from nulz.qt_ui.theme import DARK_THEME, MONO_CSS, ThemeTokens
from nulz.qt_ui.ui_ids import set_ui_ids


class CanTxConfirmCard(QFrame):
    """Inline operator approval card for CAN TX / active ACK actions in AgentChatDock."""

    decided = Signal(object)

    def __init__(
        self,
        request: CanTxConfirmationRequest,
        *,
        theme: ThemeTokens = DARK_THEME,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.request = request
        self._theme = theme
        self.setObjectName("AgentCanTxCard")

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(6)

        self._header_label = QLabel(f"Confirm CAN Transmit: {request.action}", self)
        self._header_label.setWordWrap(True)
        root.addWidget(self._header_label)

        mode_str = "active/ACK" if request.ack_mode else "listen-only"
        self._meta_label = QLabel(
            f"{request.interface} | {request.bitrate} bit/s | {mode_str}", self
        )
        self._meta_label.setWordWrap(True)
        root.addWidget(self._meta_label)

        self._rationale_label = QLabel(f"Rationale: {request.rationale}", self)
        self._rationale_label.setWordWrap(True)
        root.addWidget(self._rationale_label)

        self.warning_label = self._build_warning_label(request)
        if self.warning_label is not None:
            root.addWidget(self.warning_label)

        self._frames_label = self._build_frames_preview(request)
        if self._frames_label is not None:
            root.addWidget(self._frames_label)

        root.addLayout(self._build_buttons(request))
        set_ui_ids(
            (
                (self, "agent.card.can_confirm"),
                (self.deny_btn, "agent.card.can_confirm.deny_btn"),
                (self.approve_once_btn, "agent.card.can_confirm.approve_once_btn"),
                (self.approve_session_btn, "agent.card.can_confirm.approve_session_btn"),
            )
        )
        self.set_theme(theme)

    def _build_warning_label(self, request: CanTxConfirmationRequest) -> QLabel | None:
        if not request.dangerous_sids:
            return None
        details = ", ".join(
            f"0x{cid:X} SID 0x{sid:02X} ({name})" for cid, sid, name in request.dangerous_sids
        )
        warn = QLabel(
            f"WARNING: Sensitive ECU service detected ({details}). "
            "Session auto-approval is disabled.",
            self,
        )
        warn.setWordWrap(True)
        return warn

    def _build_frames_preview(self, request: CanTxConfirmationRequest) -> QLabel | None:
        if not request.frames:
            return None
        preview_lines = []
        for idx, frame in enumerate(request.frames[:8], start=1):
            ext = "EXT" if frame.is_extended_id else "STD"
            rtr = " RTR" if frame.is_remote_frame else ""
            data_str = frame.data_hex() or "(empty)"
            preview_lines.append(
                f"{idx}. {frame.id_hex()} [{ext}{rtr} DLC={len(frame.data)}] {data_str}"
            )
        if len(request.frames) > 8:
            preview_lines.append(f"... (+{len(request.frames) - 8} more frames)")
        frames_lbl = QLabel("\n".join(preview_lines), self)
        frames_lbl.setWordWrap(True)
        return frames_lbl

    def _build_buttons(self, request: CanTxConfirmationRequest) -> QHBoxLayout:
        btns = QHBoxLayout()
        btns.setSpacing(6)

        self.deny_btn = QPushButton("Deny", self)
        self.deny_btn.setProperty("danger", "true")
        self.deny_btn.setAutoDefault(False)
        self.deny_btn.clicked.connect(
            lambda: self._resolve(CanTxApprovalDecision("deny", "Denied in chat card"))
        )
        btns.addWidget(self.deny_btn)
        btns.addStretch(1)

        self.approve_once_btn = QPushButton("Approve Once", self)
        self.approve_once_btn.setProperty("accent", "true")
        self.approve_once_btn.setAutoDefault(False)
        self.approve_once_btn.clicked.connect(
            lambda: self._resolve(
                CanTxApprovalDecision("approve_once", "Approved once in chat card")
            )
        )
        btns.addWidget(self.approve_once_btn)

        self.approve_session_btn = QPushButton("Allow TX IDs (Session)", self)
        self.approve_session_btn.setAutoDefault(False)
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
        self.approve_session_btn.clicked.connect(
            lambda: self._resolve(
                CanTxApprovalDecision(
                    "approve_session_ids", "Approved TX IDs for session in chat card"
                )
            )
        )
        btns.addWidget(self.approve_session_btn)
        return btns

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.setStyleSheet(
            f"#AgentCanTxCard {{ background: {theme.raised}; "
            f"border: 1px solid {theme.amber}; border-radius: 5px; }}"
        )
        self._header_label.setStyleSheet(
            f"font-weight: 700; font-size: 12px; color: {theme.amber}; "
            "border: none; background: transparent;"
        )
        self._meta_label.setStyleSheet(
            f"font-family: {MONO_CSS}; font-size: 10px; color: {theme.soft}; "
            "border: none; background: transparent;"
        )
        self._rationale_label.setStyleSheet(
            f"color: {theme.text}; border: none; background: transparent;"
        )
        if self.warning_label is not None:
            warn_bg = "#4a1717" if theme.is_dark else "#fdecec"
            warn_fg = "#ffd4d4" if theme.is_dark else "#8c1d18"
            self.warning_label.setStyleSheet(
                f"background: {warn_bg}; color: {warn_fg}; border: 1px solid #d9534f; "
                "border-radius: 3px; padding: 5px; font-weight: 600;"
            )
        if self._frames_label is not None:
            self._frames_label.setStyleSheet(
                f"font-family: {MONO_CSS}; font-size: 10px; color: {theme.soft}; "
                f"background: {theme.cell}; border: none; padding: 5px; border-radius: 3px;"
            )

    def _resolve(self, decision: CanTxApprovalDecision) -> None:
        self.deny_btn.setEnabled(False)
        self.approve_once_btn.setEnabled(False)
        self.approve_session_btn.setEnabled(False)
        self.decided.emit(decision)
