"""Shared workbench chrome: clickable ProtocolFooter and transient ToastStack."""

from __future__ import annotations

from collections import deque
import time
from typing import Callable

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QMouseEvent, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.controller import ViewSnapshot
from tools.can_dashboard.qt_ui.icons import render_icon, render_pixmap
from tools.can_dashboard.qt_ui.theme import (
    DARK_THEME,
    MONO_CSS,
    MONO_FONT_FAMILIES,
    ThemeTokens,
    scaled_px,
)


class _ElidedLabel(QLabel):
    """Single-line label that elides overflow with '...' and reveals full text in a tooltip on demand."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__("", parent)
        self._full_text: str = ""
        self.set_full_text(text)

    def full_text(self) -> str:
        return self._full_text

    def set_full_text(self, text: str) -> None:
        if text == self._full_text:
            return
        self._full_text = text
        self._apply_elided()

    def _apply_elided(self) -> None:
        avail = max(16, self.contentsRect().width() - 2)
        elided = self.fontMetrics().elidedText(
            self._full_text, Qt.TextElideMode.ElideRight, avail
        )
        if self.text() != elided:
            super().setText(elided)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_elided()

    def event(self, ev) -> bool:
        from PySide6.QtCore import QEvent
        from PySide6.QtWidgets import QToolTip

        if ev.type() == QEvent.Type.ToolTip and self._full_text:
            QToolTip.showText(ev.globalPos(), self._full_text, self)  # type: ignore[attr-defined]
            return True
        return super().event(ev)


class _ClickableLabel(QLabel):
    clicked = Signal()

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._dynamic_tooltip: str = ""

    def set_dynamic_tooltip(self, tip: str) -> None:
        self._dynamic_tooltip = tip

    def event(self, ev) -> bool:
        from PySide6.QtCore import QEvent
        from PySide6.QtWidgets import QToolTip

        if ev.type() == QEvent.Type.ToolTip and self._dynamic_tooltip:
            QToolTip.showText(ev.globalPos(), self._dynamic_tooltip, self)  # type: ignore[attr-defined]
            return True
        return super().event(ev)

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
        self._last_meta_update_mono: float = 0.0
        self._last_meta_static_sig: tuple | None = None
        self._last_health_text: str = ""
        self._last_health_update_mono: float = 0.0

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
        self.meta_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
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

        self.health_row = _ElidedLabel("")
        self.health_row.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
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
        self._last_meta_static_sig = None
        fs = scaled_px(10)
        self._sep.setStyleSheet(f"background-color: {theme.line}; border: none;")
        self._sep.setFixedSize(1, scaled_px(13))
        ico_s = scaled_px(12)
        self._health_icon.setFixedSize(ico_s, ico_s)
        self._health_icon.setPixmap(render_pixmap("health", theme.cyan, ico_s))
        btn_s = scaled_px(20)
        self.health_btn.setFixedSize(btn_s, btn_s)
        self.health_btn.setIcon(
            render_icon("down", theme.cyan if self._expanded else theme.soft, scaled_px(11))
        )
        self.meta_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: {fs}px;")
        self.health_row.setStyleSheet(
            f"color: {theme.muted}; font-family: {MONO_CSS}; font-size: {fs}px; "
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
        source_short: str = "CAN",
        can_id: int = 0x6F0,
        ui_rate: int = 20,
        watch_label: str = "OFF",
        protocol_version: int | None = None,
        schema_crc: int | None = None,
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
            f'<span style="color:{color};font-family:{MONO_CSS};font-size:{scaled_px(10)}px;font-weight:700;">'
            f'\u25cf {short}</span>'
        )
        if badge_html != self._last_badge_html:
            self._last_badge_html = badge_html
            self.status_badge.setText(badge_html)

        now_mono = time.monotonic()
        static_sig = (
            t.name,
            short,
            source_short,
            can_id,
            ui_rate,
            watch_label,
            protocol_version,
            schema_crc,
            in_replay,
            demo,
            view.source_active,
            view.status.label,
        )
        if (
            static_sig == self._last_meta_static_sig
            and self._last_meta_html
            and (now_mono - self._last_meta_update_mono) < 0.25
        ):
            return
        self._last_meta_static_sig = static_sig
        self._last_meta_update_mono = now_mono

        sep = f'<span style="color:{t.muted};"> \u00b7 </span>'
        prof_part = (
            f"v{protocol_version} <b style='color:{t.soft}'>0x{schema_crc:04X}</b>"
            if protocol_version is not None and schema_crc is not None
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
            f'{sep}<span style="color:{t.muted};">Watch <b style="color:{t.soft};">{watch_label}</b></span>'
            f'{sep}<span style="color:{t.muted};"><b style="color:{t.soft};">{rate_short}</b></span>'
            f'{sep}<span style="color:{t.muted};">UI <b style="color:{t.soft};">{ui_text}</b></span>'
            f'{sep}<span style="color:{t.muted};">Err <b style="color:{t.soft};">{err_cnt}</b></span>'
            f'{sep}<span style="color:{t.muted};">ID <b style="color:{t.soft};">0x{can_id:03X}</b></span>'
        )
        if html != self._last_meta_html:
            self._last_meta_html = html
            self.meta_label.setText(html)
            health_summary = " · ".join(f"{k}={v}" for k, v in view.health.items()) or "ok"
            self.meta_label.set_dynamic_tooltip(
                f"Status:       {view.status.label}\n"
                f"Interface:    {source_short} · 500 kbit/s · ID 0x{can_id:03X}\n"
                f"Protocol:     {view.schema_text}\n"
                f"Dynamic Watch: {watch_label}\n"
                f"CAN Rate:     {view.rate_text}\n"
                f"UI Refresh:   {ui_text}\n"
                f"Counters:     {view.loss_text} ({health_summary})\n"
                f"Control:      {control_status}\n"
                f"Recording:    {record_status}\n"
                "(Click for Protocol & Schema Info)"
            )
        if self._expanded:
            now_mono = time.monotonic()
            if (now_mono - self._last_health_update_mono) >= 0.25 or not self._last_health_text:
                self._last_health_update_mono = now_mono
                health_parts = [f"{k} {v}" for k, v in view.health.items()]
                health_parts.append(f"ctrl {control_status}")
                health_parts.append(f"{record_status}")
                health_txt = "  \u00b7  ".join(health_parts)
                if health_txt != self._last_health_text:
                    self._last_health_text = health_txt
                    self.health_row.set_full_text(health_txt)


class ToastStack(QWidget):
    """Non-blocking toast notification stack anchored to bottom-right.

    Transient toasts auto-dismiss after ``duration_ms``; ``persistent=True``
    toasts stay visible until dismissed manually or via ``dismiss(toast_key)``.
    """

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._interactive_count = 0
        self._keyed_removers: dict[str, Callable[[], None]] = {}
        self._entries: list[
            tuple[QFrame, QLabel, QPushButton | None, QToolButton | None]
        ] = []
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(6)
        self._layout.addStretch(1)
        self.hide()

    def dismiss(self, toast_key: str) -> bool:
        """Dismiss an active keyed toast if present."""
        remover = self._keyed_removers.get(toast_key)
        if remover is None:
            return False
        remover()
        return True

    def has_toast(self, toast_key: str) -> bool:
        """Return whether a keyed toast is currently displayed."""
        return toast_key in self._keyed_removers

    def push(
        self,
        message: str,
        *,
        duration_ms: int = 3200,
        action_label: str | None = None,
        on_action: Callable[[], None] | None = None,
        persistent: bool = False,
        toast_key: str | None = None,
        dismiss_on_action: bool = True,
    ) -> None:
        if toast_key:
            self.dismiss(toast_key)

        frame = QFrame(self)
        frame.setObjectName("ToastItem")
        if toast_key:
            frame.setProperty("toast_key", toast_key)
        frame.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        box = QHBoxLayout(frame)
        box.setContentsMargins(10, 5, 8 if persistent else 10, 5)
        box.setSpacing(8)
        lbl = QLabel(message, frame)
        lbl.setTextFormat(Qt.TextFormat.PlainText)
        lbl.setWordWrap(True)
        lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        box.addWidget(lbl, 1)

        has_action = bool(action_label and on_action is not None)
        interactive = has_action or bool(persistent)
        removed = False
        action_btn: QPushButton | None = None
        close_btn: QToolButton | None = None

        entry_box: list[
            tuple[QFrame, QLabel, QPushButton | None, QToolButton | None]
        ] = []

        def _remove() -> None:
            nonlocal removed
            if removed:
                return
            removed = True
            if toast_key and self._keyed_removers.get(toast_key) is _remove:
                self._keyed_removers.pop(toast_key, None)
            if entry_box:
                try:
                    self._entries.remove(entry_box[0])
                except ValueError:
                    pass
            if interactive:
                self._interactive_count = max(0, self._interactive_count - 1)
                if self._interactive_count == 0:
                    self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            frame.hide()
            frame.setParent(None)
            frame.deleteLater()
            if self._layout.count() <= 1:
                self.hide()
            else:
                self.reposition()

        if toast_key:
            self._keyed_removers[toast_key] = _remove

        if interactive:
            self._interactive_count += 1
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, False)

        if has_action and on_action is not None:
            action_btn = QPushButton(action_label or "", frame)
            action_btn.setObjectName("ToastActionBtn")
            action_btn.setFixedHeight(scaled_px(22))

            def _trigger() -> None:
                if dismiss_on_action:
                    try:
                        on_action()
                    finally:
                        _remove()
                else:
                    on_action()

            action_btn.clicked.connect(_trigger)
            box.addWidget(action_btn)

        if persistent:
            close_btn = QToolButton(frame)
            close_btn.setObjectName("ToastCloseBtn")
            close_btn.setText("\u00d7")
            close_btn.setToolTip("Dismiss")
            close_sz = scaled_px(20)
            close_btn.setFixedSize(close_sz, close_sz)
            close_btn.clicked.connect(_remove)
            box.addWidget(close_btn)

        entry = (frame, lbl, action_btn, close_btn)
        entry_box.append(entry)
        self._entries.append(entry)
        self._layout.addWidget(frame)
        frame.show()
        self.show()
        self.reposition()
        if not persistent:
            delay = max(duration_ms, 5000 if has_action else duration_ms)
            QTimer.singleShot(delay, self, _remove)

    def reposition(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        min_w = scaled_px(260)
        max_w = scaled_px(380)
        width = min(max_w, max(min_w, parent.width() // 3))
        btn_h = scaled_px(22)
        close_sz = scaled_px(20)
        for frame, lbl, action_btn, close_btn in self._entries:
            if action_btn is not None:
                action_btn.setFixedHeight(btn_h)
            if close_btn is not None:
                close_btn.setFixedSize(close_sz, close_sz)
            extra_w = (action_btn.sizeHint().width() + 12 if action_btn is not None else 0) + (
                close_sz + 8 if close_btn is not None else 0
            )
            avail_w = max(120, width - max(28, extra_w + 24))
            text_h = lbl.heightForWidth(avail_w)
            ctrl_h = max(
                btn_h if action_btn is not None else 0,
                close_sz if close_btn is not None else 0,
            )
            row_h = max(text_h, ctrl_h, scaled_px(18))
            frame.setMinimumHeight(max(scaled_px(30), row_h + 12))
        self.setFixedWidth(width)
        self._layout.invalidate()
        self._layout.activate()
        hint_h = self._layout.totalHeightForWidth(width)
        if hint_h <= 0:
            hint_h = self.sizeHint().height()
        hint_h = max(scaled_px(32), hint_h)
        self.resize(width, hint_h)
        x = max(12, parent.width() - self.width() - 16)
        y = max(48, parent.height() - self.height() - 36)
        self.move(x, y)
        self.raise_()


class FpsOverlay(QWidget):
    """Optional HUD showing live UI FPS (or IDLE state) and frametime sparkline.

    When ``inline=True`` (the default inside the workspace tab bar), the widget
    renders as a compact horizontal pill that never overlaps ``QScrollArea``,
    preserving Qt's backing-store scroll-blit fast path.
    """

    def __init__(self, parent: QWidget, *, inline: bool = False) -> None:
        super().__init__(parent)
        self._inline: bool = bool(inline)
        if not self._inline:
            self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._theme: ThemeTokens = DARK_THEME
        self._frame_times_ms: deque[float] = deque(maxlen=60)
        self._tick_stamps: deque[float] = deque(maxlen=128)
        self._fps: float = 0.0
        self._avg_ms: float = 0.0
        self._idle: bool = True
        self._last_repaint: float = 0.0
        self._apply_size()
        self.hide()

    def _apply_size(self) -> None:
        if self._inline:
            self.setFixedSize(scaled_px(176), scaled_px(22))
        else:
            self.setFixedSize(scaled_px(148), scaled_px(48))

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._apply_size()
        self.reposition()
        if self.isVisible():
            self.update()

    def record_frame(
        self,
        work_ms: float,
        now_mono: float | None = None,
        *,
        idle: bool = False,
    ) -> None:
        now = time.monotonic() if now_mono is None else now_mono
        idle_flag = bool(idle)
        mode_changed = idle_flag != self._idle
        if mode_changed:
            self._idle = idle_flag
            self._tick_stamps.clear()
            self._fps = 0.0
        self._frame_times_ms.append(max(0.0, float(work_ms)))
        self._tick_stamps.append(now)
        # Keep a 1-second sliding window so FPS responds immediately to mode/rate changes.
        cutoff = now - 1.0
        while len(self._tick_stamps) > 2 and self._tick_stamps[0] < cutoff:
            self._tick_stamps.popleft()
        if len(self._tick_stamps) >= 2:
            span = self._tick_stamps[-1] - self._tick_stamps[0]
            if span > 0.001:
                self._fps = (len(self._tick_stamps) - 1) / span
        if self._frame_times_ms:
            self._avg_ms = sum(self._frame_times_ms) / len(self._frame_times_ms)
        if self.isVisible() and (mode_changed or (now - self._last_repaint >= 0.125)):
            self._last_repaint = now
            self.update()

    def reposition(self) -> None:
        if self._inline:
            return
        parent = self.parentWidget()
        if parent is None:
            return
        x = max(8, parent.width() - self.width() - 12)
        y = 8
        self.move(x, y)
        self.raise_()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        t = self._theme
        rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        bg = QColor(t.cell if self._inline else (t.dialog_bg if t.is_dark else t.surface))
        if not self._inline:
            bg.setAlpha(220)
        painter.setBrush(bg)
        painter.setPen(QPen(QColor(t.line), 1.0))
        painter.drawRoundedRect(rect, 3.0, 3.0)

        font = QFont(MONO_FONT_FAMILIES[0])
        font.setStyleHint(QFont.StyleHint.Monospace)
        font.setPixelSize(scaled_px(10))
        font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(font)

        if self._idle:
            fps_col = QColor(t.soft)
            fps_text = "IDLE"
        else:
            fps_col = QColor(
                t.green if self._fps >= 50.0 else (t.amber if self._fps >= 28.0 else t.red)
            )
            fps_text = f"{self._fps:4.1f} FPS" if self._fps > 0.0 else "-- FPS"

        pad_x = float(scaled_px(6))
        if self._inline:
            h = float(self.height())
            fps_w = float(scaled_px(56))
            ms_w = float(scaled_px(44))
            painter.setPen(fps_col)
            painter.drawText(
                QRectF(pad_x, 0.0, fps_w, h),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                fps_text,
            )
            painter.setPen(QColor(t.soft))
            painter.drawText(
                QRectF(pad_x + fps_w, 0.0, ms_w, h),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                f"{self._avg_ms:4.1f}ms",
            )
            plot_x = pad_x + fps_w + ms_w + 6.0
            plot = QRectF(plot_x, 3.0, max(12.0, self.width() - plot_x - pad_x), max(8.0, h - 6.0))
        else:
            header_h = float(scaled_px(15))
            top_y = float(scaled_px(3))
            painter.setPen(fps_col)
            painter.drawText(
                QRectF(pad_x, top_y, self.width() * 0.52, header_h),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                fps_text,
            )
            painter.setPen(QColor(t.soft))
            painter.drawText(
                QRectF(self.width() * 0.48, top_y, self.width() * 0.52 - pad_x, header_h),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                f"{self._avg_ms:4.1f} ms",
            )
            plot_top = top_y + header_h + 2.0
            plot = QRectF(pad_x, plot_top, self.width() - 2.0 * pad_x, max(8.0, self.height() - plot_top - 4.0))

        # Frametime sparkline (0..25 ms ceiling, 16.7ms 60Hz reference dashed rule).
        ceiling = max(20.0, max(self._frame_times_ms, default=16.7) * 1.15)
        ref_y = plot.bottom() - (16.7 / ceiling) * plot.height()
        ref_pen = QPen(QColor(t.muted), 1.0, Qt.PenStyle.DotLine)
        painter.setPen(ref_pen)
        painter.drawLine(QPointF(plot.left(), ref_y), QPointF(plot.right(), ref_y))

        samples = list(self._frame_times_ms)
        if len(samples) >= 2:
            path = QPainterPath()
            n = len(samples)
            for i, ms in enumerate(samples):
                px = plot.left() + (i / max(1, n - 1)) * plot.width()
                py = plot.bottom() - min(1.0, ms / ceiling) * plot.height()
                if i == 0:
                    path.moveTo(px, py)
                else:
                    path.lineTo(px, py)
            line_col = QColor(
                t.green if self._avg_ms <= 8.0 else (t.amber if self._avg_ms <= 16.7 else t.red)
            )
            painter.setPen(QPen(line_col, 1.3))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawPath(path)
        painter.end()

