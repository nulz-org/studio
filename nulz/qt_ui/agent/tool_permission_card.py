"""Inline ToolPermissionCard for approving external MCP or local CLI tool calls."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QEvent, QSize, QTimer, Signal
from PySide6.QtWidgets import (
    QFrame,
    QLabel,
    QSizePolicy,
    QStyle,
    QStyleOptionButton,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.agent._card_layout import (
    AdaptiveActionLayout,
    BoundedFitScrollArea,
    CardRootLayout,
    ElidedPushButton,
    WrappedTextBlock,
    configure_wrapped_label,
    fit_scroll_body,
)
from nulz.qt_ui.theme import DARK_THEME, MONO_CSS, ThemeTokens, scaled_px
from nulz.qt_ui.ui_ids import set_ui_ids

if TYPE_CHECKING:
    from PySide6.QtGui import QResizeEvent, QShowEvent

MAX_PERMISSION_BODY_HEIGHT = 180


class ToolPermissionCard(QFrame):
    """Compact inline approval card for external MCP or local CLI tool requests."""

    decided = Signal(str, str)  # (request_id, decision)

    def __init__(
        self,
        payload: dict[str, Any],
        *,
        theme: ThemeTokens = DARK_THEME,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.request_id = str(payload.get("request_id") or "")
        self.payload = dict(payload)
        self._theme = theme
        self._fitting = False
        self.setObjectName("AgentPermissionCard")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

        is_mcp = bool(payload.get("is_mcp", False))
        server_name = str(payload.get("server_name") or "").strip()
        tool_name = str(payload.get("tool_name") or "").strip()
        display_label = str(payload.get("display_label") or tool_name or "tool")
        args_preview = str(payload.get("arguments_preview") or "").strip()

        root = CardRootLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(6)

        kind_prefix = "MCP Tool Permission" if is_mcp else "CLI Tool Permission"
        self.header_label = configure_wrapped_label(QLabel(kind_prefix, self))
        root.add_widget(self.header_label)

        self._scroll = BoundedFitScrollArea(
            max_body_height=MAX_PERMISSION_BODY_HEIGHT,
            min_target_height=20,
            min_readable_height=44,
            parent=self,
        )
        self._scroll.viewport_resized.connect(self._fit_scroll_height)

        self._body = QWidget(self._scroll)
        self._body.setObjectName("AgentPermissionBody")
        self._body_layout = QVBoxLayout(self._body)
        self._body_layout.setContentsMargins(0, 0, 2, 2)
        self._body_layout.setSpacing(6)

        self.tool_label = WrappedTextBlock(display_label, self._body)
        self._body_layout.addWidget(self.tool_label)

        self.args_label: WrappedTextBlock | None = None
        if args_preview:
            clipped = args_preview if len(args_preview) <= 260 else args_preview[:257] + "..."
            lbl = WrappedTextBlock(clipped, self._body)
            self._body_layout.addWidget(lbl)
            self.args_label = lbl

        self._scroll.setWidget(self._body)
        root.add_widget(self._scroll, 1)

        self._buttons_layout = self._build_action_buttons(
            is_mcp=is_mcp, server_name=server_name, tool_name=tool_name
        )
        root.add_layout(self._buttons_layout)
        set_ui_ids(
            (
                (self, "agent.card.tool_permission"),
                (self.deny_btn, "agent.card.tool_permission.deny_btn"),
                (self.allow_once_btn, "agent.card.tool_permission.allow_once_btn"),
                (self.allow_scope_btn, "agent.card.tool_permission.allow_scope_btn"),
                (self.allow_all_btn, "agent.card.tool_permission.allow_all_btn"),
            )
        )
        self.set_theme(theme)
        QTimer.singleShot(0, self, self._fit_scroll_height)

    def _build_action_buttons(
        self,
        *,
        is_mcp: bool,
        server_name: str,
        tool_name: str,
    ) -> AdaptiveActionLayout:
        btns = AdaptiveActionLayout(spacing=6)
        btns.setContentsMargins(0, 2, 0, 0)

        self.deny_btn = ElidedPushButton("Deny", self)
        self.deny_btn.setProperty("danger", "true")
        self.deny_btn.setAutoDefault(False)
        self.deny_btn.clicked.connect(lambda: self._resolve("deny"))
        btns.addWidget(self.deny_btn)

        self.allow_once_btn = ElidedPushButton("Allow Once", self)
        self.allow_once_btn.setProperty("accent", "true")
        self.allow_once_btn.setAutoDefault(False)
        self.allow_once_btn.clicked.connect(lambda: self._resolve("allow_once"))
        btns.addWidget(self.allow_once_btn)

        if is_mcp and server_name:
            self._full_scope_label = f"Allow {server_name}"
            self._fallback_scope_label = "Allow Server (Session)"
        else:
            self._full_scope_label = "Allow Tool (Session)"
            self._fallback_scope_label = "Allow Tool (Session)"

        self.allow_scope_btn = ElidedPushButton(self._full_scope_label, self)
        self.allow_scope_btn.setAutoDefault(False)
        self.allow_scope_btn.setToolTip(
            f"Allow all calls from {server_name or tool_name} for this chat session"
        )
        self.allow_scope_btn.clicked.connect(lambda: self._resolve("allow_scope_session"))
        btns.addWidget(self.allow_scope_btn)

        self.allow_all_btn = ElidedPushButton("Allow All (Session)", self)
        self.allow_all_btn.setAutoDefault(False)
        self.allow_all_btn.setToolTip(
            "Auto-approve all MCP servers and CLI tools for the rest of this chat session"
        )
        self.allow_all_btn.clicked.connect(lambda: self._resolve("allow_all_session"))
        btns.addWidget(self.allow_all_btn)
        return btns

    def _sync_scope_button_label(self) -> None:
        if self._full_scope_label == self._fallback_scope_label:
            return
        btn = self.allow_scope_btn
        btn.ensurePolished()
        opt = QStyleOptionButton()
        btn.initStyleOption(opt)
        opt.text = self._full_scope_label
        fm = btn.fontMetrics()
        needed_w = (
            btn.style()
            .sizeFromContents(
                QStyle.ContentsType.CT_PushButton,
                opt,
                QSize(fm.horizontalAdvance(self._full_scope_label), fm.height()),
                btn,
            )
            .width()
            + 2
        )
        root = self.layout()
        lm_lr = (root.contentsMargins().left() + root.contentsMargins().right()) if root else 20
        avail_w = self.contentsRect().width() - lm_lr
        if avail_w < 80:
            parent = self.parentWidget()
            parent_w = parent.contentsRect().width() if parent is not None else 0
            avail_w = (parent_w - 36) if parent_w >= 120 else 260
        target = self._full_scope_label if needed_w <= avail_w else self._fallback_scope_label
        if btn.text() != target:
            btn.setText(target)
            self._buttons_layout.invalidate()

    def _fit_scroll_height(self) -> None:
        if self._fitting:
            return
        self._fitting = True
        try:
            self._sync_scope_button_label()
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
        self.setStyleSheet(
            f"QFrame#AgentPermissionCard {{ background: {theme.raised}; "
            f"border: 1px solid {theme.cyan}; border-radius: 7px; }}"
            "QScrollArea { background: transparent; border: none; }"
            "QWidget#AgentPermissionBody { background: transparent; }"
        )
        self.header_label.setStyleSheet(
            f"font-weight: 700; font-size: {scaled_px(11)}px; color: {theme.cyan}; "
            "background: transparent;"
        )
        self.tool_label.set_box_metrics(pad_h=0, pad_v=0, border_px=0)
        self.tool_label.setStyleSheet(
            f"QTextEdit {{ font-family: {MONO_CSS}; font-size: {scaled_px(11)}px; "
            f"font-weight: 600; color: {theme.text}; background: transparent; "
            "border: none; padding: 0px; }"
        )
        if self.args_label is not None:
            args_pad_v = scaled_px(4)
            args_pad_h = scaled_px(6)
            self.args_label.set_box_metrics(pad_h=args_pad_h, pad_v=args_pad_v, border_px=1)
            self.args_label.setStyleSheet(
                f"QTextEdit {{ font-family: {MONO_CSS}; font-size: {scaled_px(10)}px; "
                f"color: {theme.soft}; background: {theme.cell}; "
                f"border: 1px solid {theme.thin}; border-radius: 4px; "
                f"padding: {args_pad_v}px {args_pad_h}px; }}"
            )
        self._fit_scroll_height()

    def _resolve(self, decision: str) -> None:
        for btn in (self.deny_btn, self.allow_once_btn, self.allow_scope_btn, self.allow_all_btn):
            btn.setEnabled(False)
        self.decided.emit(self.request_id, decision)
