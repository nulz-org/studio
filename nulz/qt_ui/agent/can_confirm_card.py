"""Inline bus TX confirmation card rendered inside AgentChatDock during agent turns."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QTimer, Signal
from PySide6.QtWidgets import (
    QFrame,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from nulz.mcp.bridge import (
    CanTxApprovalDecision,
    CanTxConfirmationRequest,
)
from nulz.qt_ui.agent._card_layout import (
    AdaptiveActionLayout,
    BoundedFitScrollArea,
    CardRootLayout,
    ElidedPushButton,
    configure_wrapped_label,
    fit_scroll_body,
    soft_break_long_tokens,
)
from nulz.qt_ui.theme import DARK_THEME, MONO_CSS, ThemeTokens, scaled_px
from nulz.qt_ui.ui_ids import set_ui_ids

if TYPE_CHECKING:
    from PySide6.QtGui import QResizeEvent, QShowEvent

MAX_CAN_TX_BODY_HEIGHT = 220


class CanTxConfirmCard(QFrame):
    """Inline operator approval card for raw bus TX / active ACK actions in AgentChatDock."""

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
        self._fitting = False
        self.setObjectName("AgentCanTxCard")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

        root = CardRootLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(6)

        self._header_label = configure_wrapped_label(
            QLabel(soft_break_long_tokens(request.header_title()), self)
        )
        root.add_widget(self._header_label)

        meta_lines = [request.meta_summary()]
        details_line = request.details_summary()
        if details_line:
            meta_lines.append(details_line)
        self._meta_label = configure_wrapped_label(
            QLabel(soft_break_long_tokens("\n".join(meta_lines)), self)
        )
        root.add_widget(self._meta_label)

        self._scroll = BoundedFitScrollArea(
            max_body_height=MAX_CAN_TX_BODY_HEIGHT,
            min_target_height=24,
            min_readable_height=48,
            parent=self,
        )
        self._scroll.viewport_resized.connect(self._fit_scroll_height)

        self._body = QWidget(self._scroll)
        self._body.setObjectName("AgentCanTxBody")
        self._body_layout = QVBoxLayout(self._body)
        self._body_layout.setContentsMargins(0, 0, 2, 2)
        self._body_layout.setSpacing(6)

        self.warning_label = self._build_warning_label(request)
        if self.warning_label is not None:
            self._body_layout.addWidget(self.warning_label)

        self._rationale_label = configure_wrapped_label(
            QLabel(soft_break_long_tokens(f"Rationale: {request.rationale}"), self._body)
        )
        self._body_layout.addWidget(self._rationale_label)

        self._frames_label = self._build_frames_preview(request)
        if self._frames_label is not None:
            self._body_layout.addWidget(self._frames_label)

        self._scroll.setWidget(self._body)
        root.add_widget(self._scroll, 1)

        self._buttons_layout = self._build_buttons(request)
        root.add_layout(self._buttons_layout)
        set_ui_ids(
            (
                (self, "agent.card.can_confirm"),
                (self.deny_btn, "agent.card.can_confirm.deny_btn"),
                (self.approve_once_btn, "agent.card.can_confirm.approve_once_btn"),
                (self.approve_session_btn, "agent.card.can_confirm.approve_session_btn"),
            )
        )
        self.set_theme(theme)
        QTimer.singleShot(0, self, self._fit_scroll_height)

    def _build_warning_label(self, request: CanTxConfirmationRequest) -> QLabel | None:
        if not request.dangerous_sids:
            return None
        details = ", ".join(
            f"0x{cid:02X} SID 0x{sid:02X} ({name})"
            if (not request.is_can and cid <= 0xFF)
            else f"0x{cid:X} SID 0x{sid:02X} ({name})"
            for cid, sid, name in request.dangerous_sids
        )
        return configure_wrapped_label(
            QLabel(
                soft_break_long_tokens(
                    f"WARNING: Sensitive ECU service detected ({details}). "
                    "Session auto-approval is disabled."
                ),
                self._body,
            )
        )

    def _build_frames_preview(self, request: CanTxConfirmationRequest) -> QLabel | None:
        if not request.frames:
            return None
        preview_lines = []
        for idx, frame in enumerate(request.frames[:8], start=1):
            data_str = frame.data_hex() or "(empty)"
            if request.is_can:
                ext = "EXT" if frame.is_extended_id else "STD"
                rtr = " RTR" if frame.is_remote_frame else ""
                tag = f"{ext}{rtr} DLC={len(frame.data)}"
            else:
                proto_tag = frame.meta_label or request.protocol.upper() or request.bus_label()
                delay_tag = f" +{frame.delay_ms:g}ms" if frame.delay_ms > 0 else ""
                tag = f"{proto_tag}{delay_tag} · {len(frame.data)}B"
            preview_lines.append(f"{idx}. {frame.id_hex()} [{tag}] {data_str}")
        if len(request.frames) > 8:
            preview_lines.append(f"... (+{len(request.frames) - 8} more frames)")
        return configure_wrapped_label(
            QLabel(soft_break_long_tokens("\n".join(preview_lines)), self._body)
        )

    def _build_buttons(self, request: CanTxConfirmationRequest) -> AdaptiveActionLayout:
        btns = AdaptiveActionLayout(spacing=6)
        btns.setContentsMargins(0, 2, 0, 0)

        self.deny_btn = ElidedPushButton("Deny", self)
        self.deny_btn.setProperty("danger", "true")
        self.deny_btn.setAutoDefault(False)
        self.deny_btn.clicked.connect(
            lambda: self._resolve(CanTxApprovalDecision("deny", "Denied in chat card"))
        )
        btns.addWidget(self.deny_btn)

        self.approve_once_btn = ElidedPushButton("Approve Once", self)
        self.approve_once_btn.setProperty("accent", "true")
        self.approve_once_btn.setAutoDefault(False)
        self.approve_once_btn.clicked.connect(
            lambda: self._resolve(
                CanTxApprovalDecision("approve_once", "Approved once in chat card")
            )
        )
        btns.addWidget(self.approve_once_btn)

        grant_btn_text = "Allow TX IDs (Session)" if request.is_can else "Allow Targets (Session)"
        self.approve_session_btn = ElidedPushButton(grant_btn_text, self)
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
        grant_note = (
            "Approved TX IDs for session in chat card"
            if request.is_can
            else "Approved bus targets for session in chat card"
        )
        self.approve_session_btn.clicked.connect(
            lambda: self._resolve(CanTxApprovalDecision("approve_session_ids", grant_note))
        )
        btns.addWidget(self.approve_session_btn)
        return btns

    def _fit_scroll_height(self) -> None:
        if self._fitting:
            return
        self._fitting = True
        try:
            fit_scroll_body(self._scroll, self._body, self._body_layout)
            self._buttons_layout.invalidate()
            self.updateGeometry()
        finally:
            self._fitting = False

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._fit_scroll_height()
        QTimer.singleShot(0, self, self._fit_scroll_height)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._fit_scroll_height()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._fit_scroll_height()

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        pad = scaled_px(5)
        self.setStyleSheet(
            f"#AgentCanTxCard {{ background: {theme.raised}; "
            f"border: 1px solid {theme.amber}; border-radius: 5px; }}"
            "QScrollArea { background: transparent; border: none; }"
            "QWidget#AgentCanTxBody { background: transparent; }"
        )
        self._header_label.setStyleSheet(
            f"font-weight: 700; font-size: {scaled_px(12)}px; color: {theme.amber}; "
            "border: none; background: transparent;"
        )
        self._meta_label.setStyleSheet(
            f"font-family: {MONO_CSS}; font-size: {scaled_px(10)}px; color: {theme.soft}; "
            "border: none; background: transparent;"
        )
        self._rationale_label.setStyleSheet(
            f"font-size: {scaled_px(11)}px; color: {theme.text}; "
            "border: none; background: transparent;"
        )
        if self.warning_label is not None:
            warn_bg = "#4a1717" if theme.is_dark else "#fdecec"
            warn_fg = "#ffd4d4" if theme.is_dark else "#8c1d18"
            self.warning_label.setStyleSheet(
                f"background: {warn_bg}; color: {warn_fg}; border: 1px solid #d9534f; "
                f"border-radius: 3px; padding: {pad}px; font-size: {scaled_px(11)}px; "
                "font-weight: 600;"
            )
        if self._frames_label is not None:
            self._frames_label.setStyleSheet(
                f"font-family: {MONO_CSS}; font-size: {scaled_px(10)}px; color: {theme.soft}; "
                f"background: {theme.cell}; border: none; padding: {pad}px; border-radius: 3px;"
            )
        self._fit_scroll_height()

    def _resolve(self, decision: CanTxApprovalDecision) -> None:
        self.deny_btn.setEnabled(False)
        self.approve_once_btn.setEnabled(False)
        self.approve_session_btn.setEnabled(False)
        self.decided.emit(decision)
