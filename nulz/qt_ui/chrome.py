"""Shared workbench chrome: clickable ProtocolFooter and transient ToastStack."""

from __future__ import annotations

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.controller import ViewSnapshot
from tools.can_dashboard.qt_ui.icons import render_icon, render_pixmap
from tools.can_dashboard.qt_ui.theme import DARK_THEME, MONO_CSS, ThemeTokens


class _ClickableLabel(QLabel):
    clicked = Signal()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)


class ProtocolFooter(QFrame):
    """Compact 1-row/2-row protocol status bar matching the prototype's protocol-bar."""

    info_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ProtocolFooter")
        self._theme: ThemeTokens = DARK_THEME
        self._expanded = False
        self._last_badge_html: str = ""
        self._last_meta_html: str = ""
        self._last_health_text: str = ""

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 3, 10, 3)
        outer.setSpacing(3)

        row1 = QHBoxLayout()
        row1.setContentsMargins(0, 0, 0, 0)
        row1.setSpacing(8)

        self.status_badge = QLabel("\u25cf OFF")
        self.status_badge.setTextFormat(Qt.TextFormat.RichText)
        row1.addWidget(self.status_badge)

        self._sep = QFrame(self)
        self._sep.setFrameShape(QFrame.Shape.VLine)
        self._sep.setFixedSize(1, 13)
        row1.addWidget(self._sep)

        self._health_icon = QLabel(self)
        self._health_icon.setFixedSize(12, 12)
        row1.addWidget(self._health_icon)

        self.meta_label = _ClickableLabel("")
        self.meta_label.setTextFormat(Qt.TextFormat.RichText)
        self.meta_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.meta_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 10px;")
        self.meta_label.clicked.connect(self.info_requested.emit)
        row1.addWidget(self.meta_label, 1)

        self.health_btn = QToolButton(self)
        self.health_btn.setObjectName("HealthToggleBtn")
        self.health_btn.setFixedSize(20, 20)
        self.health_btn.setCheckable(True)
        self.health_btn.setToolTip("Protocol health")
        self.health_btn.toggled.connect(self.set_expanded)
        row1.addWidget(self.health_btn)
        outer.addLayout(row1)

        self.health_row = QLabel("")
        self.health_row.setStyleSheet(
            f"font-family: {MONO_CSS}; font-size: 10px; padding-top: 3px;"
        )
        self.health_row.setVisible(False)
        outer.addWidget(self.health_row)

        self.set_theme(DARK_THEME)

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._last_badge_html = ""
        self._last_meta_html = ""
        self._sep.setStyleSheet(f"background-color: {theme.line}; border: none;")
        self._health_icon.setPixmap(render_pixmap("health", theme.cyan, 12))
        self.health_btn.setIcon(
            render_icon("down", theme.cyan if self._expanded else theme.soft, 11)
        )
        self.health_row.setStyleSheet(
            f"color: {theme.muted}; font-family: {MONO_CSS}; font-size: 10px; "
            f"border-top: 1px solid {theme.thin}; padding-top: 3px;"
        )

    def set_expanded(self, expanded: bool) -> None:
        self._expanded = bool(expanded)
        self.health_row.setVisible(self._expanded)
        self.health_btn.blockSignals(True)
        self.health_btn.setChecked(self._expanded)
        self.health_btn.blockSignals(False)
        self.health_btn.setIcon(
            render_icon("down", self._theme.cyan if self._expanded else self._theme.soft, 11)
        )

    @property
    def expanded(self) -> bool:
        return self._expanded

    def update_from_snapshot(
        self,
        view: ViewSnapshot,
        *,
        record_status: str,
        raw_record_status: str,
        control_status: str,
        feed_status: str,
        source_short: str = "CAN",
        can_id: int = 0x6F0,
        ui_rate: int = 20,
        page_label: str = "DEFAULT",
        profile_id: int | None = None,
        profile_crc: int | None = None,
        in_replay: bool = False,
        demo: bool = False,
    ) -> None:
        t = self._theme
        if in_replay:
            short, tone = "FILE", "amber"
        elif demo and view.source_active:
            short, tone = "DEMO", "amber"
        elif not view.source_active:
            short, tone = "OFF", "red"
        else:
            short, tone = "CAN", view.status.role
        color = t.role_color(tone)
        badge_html = (
            f'<span style="color:{color};font-family:{MONO_CSS};font-size:10px;font-weight:700;">'
            f'\u25cf {short}</span>'
        )
        if badge_html != self._last_badge_html:
            self._last_badge_html = badge_html
            self.status_badge.setText(badge_html)

        sep = f'<span style="color:{t.muted};"> \u00b7 </span>'
        prof_part = (
            f"v2/P{profile_id} <b style='color:{t.soft}'>0x{profile_crc:04X}</b>"
            if profile_id is not None and profile_crc is not None
            else view.schema_text
        )
        rate_short = (
            view.rate_text.replace("Groups: ", "")
            .replace(" | Frames: ", "/")
            .replace(" Hz/", "/")
        )
        health_map = dict(view.health.items())
        err_cnt = health_map.get("errors", health_map.get("err", health_map.get("malformed", 0)))
        ui_text = f"{ui_rate} Hz" if view.source_active else ("paused" if in_replay else "idle")
        html = (
            f'<span style="color:{t.cyan};">{source_short}</span>'
            f'{sep}<span style="color:{t.muted};">500k</span>'
            f'{sep}<span style="color:{t.muted};">{prof_part}</span>'
            f'{sep}<span style="color:{t.muted};">Pg <b style="color:{t.soft};">{page_label}</b></span>'
            f'{sep}<span style="color:{t.muted};"><b style="color:{t.soft};">{rate_short}</b></span>'
            f'{sep}<span style="color:{t.muted};">UI <b style="color:{t.soft};">{ui_text}</b></span>'
            f'{sep}<span style="color:{t.muted};">Err <b style="color:{t.soft};">{err_cnt}</b></span>'
            f'{sep}<span style="color:{t.muted};">ID <b style="color:{t.soft};">0x{can_id:03X}</b></span>'
        )
        if html != self._last_meta_html:
            self._last_meta_html = html
            self.meta_label.setText(html)
            health_summary = " · ".join(f"{k}={v}" for k, v in view.health.items()) or "ok"
            self.meta_label.setToolTip(
                f"Status:       {view.status.label}\n"
                f"Interface:    {source_short} · 500 kbit/s · ID 0x{can_id:03X}\n"
                f"Protocol:     {view.schema_text}\n"
                f"Dynamic Page: {page_label}\n"
                f"CAN Rate:     {view.rate_text}\n"
                f"UI Refresh:   {ui_text}\n"
                f"Counters:     {view.loss_text} ({health_summary})\n"
                f"Control:      {control_status}\n"
                f"Live Feed:    {feed_status} | {record_status}\n"
                "(Click for Protocol & Schema Info)"
            )
        if self._expanded:
            health_parts = [f"{k} {v}" for k, v in view.health.items()]
            health_parts.append(f"ctrl {control_status}")
            health_parts.append(f"feed {feed_status}")
            health_parts.append(f"{record_status}")
            health_txt = "  \u00b7  ".join(health_parts)
            if health_txt != self._last_health_text:
                self._last_health_text = health_txt
                self.health_row.setText(health_txt)


class ToastStack(QWidget):
    """Non-blocking transient toast notification stack anchored to bottom-right."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(6)
        self._layout.addStretch(1)
        self.hide()

    def push(self, message: str, *, duration_ms: int = 3200) -> None:
        frame = QFrame(self)
        frame.setObjectName("ToastItem")
        frame.setMinimumHeight(28)
        box = QHBoxLayout(frame)
        box.setContentsMargins(10, 5, 10, 5)
        lbl = QLabel(message, frame)
        lbl.setWordWrap(True)
        box.addWidget(lbl)
        self._layout.addWidget(frame)
        self.show()
        self.reposition()

        def _remove() -> None:
            frame.hide()
            frame.setParent(None)
            frame.deleteLater()
            if self._layout.count() <= 1:
                self.hide()
            else:
                self.reposition()

        QTimer.singleShot(duration_ms, _remove)

    def reposition(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        width = min(360, max(240, parent.width() // 3))
        self.setFixedWidth(width)
        self._layout.activate()
        hint_h = max(32, self.sizeHint().height())
        self.resize(width, hint_h)
        x = max(12, parent.width() - self.width() - 16)
        y = max(48, parent.height() - self.height() - 36)
        self.move(x, y)
        self.raise_()
