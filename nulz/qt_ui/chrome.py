"""Shared workbench chrome: clickable ProtocolFooter and transient ToastStack."""

from __future__ import annotations

import contextlib
import html as _html
import time
from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QHelpEvent, QMouseEvent, QResizeEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QSizePolicy,
    QStatusBar,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui._chrome_fps import FpsOverlay
from nulz.qt_ui.icons import render_icon, render_pixmap
from nulz.qt_ui.theme import (
    DARK_THEME,
    MONO_CSS,
    ThemeTokens,
    scaled_px,
)
from nulz.qt_ui.ui_ids import set_ui_id, set_ui_ids

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from nulz.controller import ViewSnapshot

__all__ = ["FpsOverlay", "ProtocolFooter", "ToastStack"]


class _ElidedLabel(QLabel):
    """Single-line label that elides overflow and reveals full text in a tooltip on demand."""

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
        elided = self.fontMetrics().elidedText(self._full_text, Qt.TextElideMode.ElideRight, avail)
        if self.text() != elided:
            super().setText(elided)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._apply_elided()

    def event(self, ev: QEvent) -> bool:
        if ev.type() == QEvent.Type.ToolTip and self._full_text and isinstance(ev, QHelpEvent):
            QToolTip.showText(ev.globalPos(), self._full_text, self)
            return True
        return super().event(ev)


class _ClickableLabel(QLabel):
    clicked = Signal()

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._dynamic_tooltip: str = ""

    def set_dynamic_tooltip(self, tip: str) -> None:
        self._dynamic_tooltip = tip

    def event(self, ev: QEvent) -> bool:
        if (
            ev.type() == QEvent.Type.ToolTip
            and self._dynamic_tooltip
            and isinstance(ev, QHelpEvent)
        ):
            QToolTip.showText(ev.globalPos(), self._dynamic_tooltip, self)
            return True
        return super().event(ev)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)


class ProtocolFooter(QStatusBar):
    """Native QStatusBar hosting protocol status summary and expandable health details."""

    info_requested = Signal()
    adapter_settings_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ProtocolFooter")
        self.setSizeGripEnabled(False)
        self._theme: ThemeTokens = DARK_THEME
        self._expanded = False
        self._last_badge_html: str = ""
        self._last_meta_html: str = ""
        self._last_adapter_html: str = ""
        self._last_adapter_visible: bool | None = None
        self._last_meta_update_mono: float = 0.0
        self._last_meta_static_sig: tuple[object, ...] | None = None
        self._last_health_text: str = ""
        self._last_health_update_mono: float = 0.0

        self.addWidget(self._build_status_container(), 1)
        self.addPermanentWidget(self._build_right_box())
        set_ui_ids(
            (
                (self, "status.bar"),
                (self.status_badge, "status.badge"),
                (self.meta_label, "status.meta"),
                (self.adapter_label, "status.adapter"),
                (self.health_row, "status.health_row"),
                (self.health_btn, "status.health_toggle"),
            )
        )
        self.set_theme(DARK_THEME)

    def _build_status_container(self) -> QWidget:
        container = QWidget(self)
        outer = QVBoxLayout(container)
        outer.setContentsMargins(6, 2, 4, 2)
        outer.setSpacing(2)

        row1 = QHBoxLayout()
        row1.setContentsMargins(0, 0, 0, 0)
        row1.setSpacing(8)
        self._row1 = row1

        self.status_badge = QLabel("\u25cf OFF", container)
        self.status_badge.setTextFormat(Qt.TextFormat.RichText)
        row1.addWidget(self.status_badge)

        self._sep = QFrame(container)
        self._sep.setFrameShape(QFrame.Shape.NoFrame)
        self._sep.setFixedSize(1, 13)
        row1.addWidget(self._sep)

        self._health_icon = QLabel(container)
        self._health_icon.setFixedSize(12, 12)
        row1.addWidget(self._health_icon)

        self.meta_label = _ClickableLabel("", container)
        self.meta_label.setTextFormat(Qt.TextFormat.RichText)
        self.meta_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.meta_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.meta_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 10px;")
        self.meta_label.clicked.connect(self.info_requested.emit)
        row1.addWidget(self.meta_label, 1)

        self._adapter_sep = QLabel("\u00b7", container)
        self._adapter_sep.setVisible(False)
        row1.addWidget(self._adapter_sep)

        self.adapter_label = _ClickableLabel("", container)
        self.adapter_label.setObjectName("StatusAdapterLink")
        self.adapter_label.setTextFormat(Qt.TextFormat.RichText)
        self.adapter_label.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        self.adapter_label.setCursor(Qt.CursorShape.PointingHandCursor)
        self.adapter_label.clicked.connect(self.adapter_settings_requested.emit)
        self.adapter_label.setVisible(False)
        row1.addWidget(self.adapter_label)

        self._tail_spacer = QWidget(container)
        self._tail_spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        self._tail_spacer.setVisible(False)
        row1.addWidget(self._tail_spacer, 1)

        outer.addLayout(row1)

        self.health_row = _ElidedLabel("", container)
        self.health_row.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.health_row.setStyleSheet(
            f"font-family: {MONO_CSS}; font-size: 10px; padding-top: 2px;"
        )
        self.health_row.setVisible(False)
        outer.addWidget(self.health_row)
        return container

    def _build_right_box(self) -> QWidget:
        self._right_box = QWidget(self)
        self._right_layout = QHBoxLayout(self._right_box)
        self._right_layout.setContentsMargins(0, 0, 2, 0)
        self._right_layout.setSpacing(6)

        self.health_btn = QToolButton(self._right_box)
        self.health_btn.setObjectName("HealthToggleBtn")
        self.health_btn.setAutoRaise(True)
        self.health_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.health_btn.setFixedSize(20, 20)
        self.health_btn.setCheckable(True)
        self.health_btn.setToolTip("Protocol health details")
        self.health_btn.toggled.connect(self.set_expanded)
        self._right_layout.addWidget(self.health_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        return self._right_box

    def add_recording_widget(self, widget: QWidget) -> None:
        """Mount the active-recording timer widget on the right side of the status bar."""
        widget.setParent(self._right_box)
        self._right_layout.insertWidget(0, widget, 0, Qt.AlignmentFlag.AlignVCenter)

    def add_fps_widget(self, widget: QWidget) -> None:
        """Mount the optional FPS/frame-time HUD on the right side of the status bar."""
        widget.setParent(self._right_box)
        idx = max(0, self._right_layout.count() - 1)
        self._right_layout.insertWidget(idx, widget, 0, Qt.AlignmentFlag.AlignVCenter)

    def _sync_health_btn_icon(self) -> None:
        icon_name = "up" if self._expanded else "down"
        color = self._theme.text if self._expanded else self._theme.soft
        self.health_btn.setIcon(render_icon(icon_name, color, scaled_px(11)))

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._last_badge_html = ""
        self._last_meta_html = ""
        self._last_adapter_html = ""
        self._last_adapter_visible = None
        self._last_meta_static_sig = None
        fs = scaled_px(10)
        self._sep.setFixedSize(1, scaled_px(13))
        self._sep.setStyleSheet(f"background-color: {theme.line}; border: none;")
        ico_s = scaled_px(12)
        self._health_icon.setFixedSize(ico_s, ico_s)
        self._health_icon.setPixmap(render_pixmap("health", theme.cyan, ico_s))
        btn_s = scaled_px(20)
        self.health_btn.setFixedSize(btn_s, btn_s)
        hover_bg = "#282828" if theme.is_dark else "#e0e0e0"
        self.health_btn.setStyleSheet(
            "QToolButton#HealthToggleBtn "
            "{ background: transparent; border: none; border-radius: 3px; padding: 0px; }"
            "QToolButton#HealthToggleBtn:hover, QToolButton#HealthToggleBtn:checked "
            f"{{ background-color: {hover_bg}; }}"
        )
        self._sync_health_btn_icon()
        self.meta_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: {fs}px;")
        self._adapter_sep.setStyleSheet(
            f"color: {theme.muted}; font-family: {MONO_CSS}; font-size: {fs}px;"
        )
        self.adapter_label.setStyleSheet(
            f"QLabel#StatusAdapterLink {{ font-family: {MONO_CSS}; font-size: {fs}px; }}"
            "QLabel#StatusAdapterLink:hover { text-decoration: underline; }"
        )
        self.health_row.setStyleSheet(
            f"color: {theme.muted}; font-family: {MONO_CSS}; font-size: {fs}px; "
            f"border-top: 1px solid {theme.thin}; padding-top: 2px;"
        )

    def set_expanded(self, expanded: bool) -> None:  # noqa: FBT001
        self._expanded = bool(expanded)
        self.health_row.setVisible(self._expanded)
        with QSignalBlocker(self.health_btn):
            self.health_btn.setChecked(self._expanded)
        self._sync_health_btn_icon()

    @property
    def expanded(self) -> bool:
        return self._expanded

    def _build_connected_meta(  # noqa: PLR0913
        self,
        view: ViewSnapshot,
        *,
        source_short: str,
        bitrate: int,
        in_replay: bool,
        demo: bool,
        protocol_mode: bool,
        is_kline: bool,
        seg_tuple: tuple[tuple[str, str], ...],
        err_cnt: int,
        record_status: str,
        control_status: str,
    ) -> tuple[str, list[str]]:
        t = self._theme
        sep = f'<span style="color:{t.muted};"> \u00b7 </span>'
        parts: list[str] = [f'<span style="color:{t.cyan};">{source_short}</span>']
        show_bitrate = not demo and not in_replay and not is_kline and bitrate > 0
        if show_bitrate:
            rate_k = f"{bitrate // 1000}k" if bitrate >= 1000 else f"{bitrate}bd"
            parts.append(f'<span style="color:{t.muted};">{rate_k}</span>')
        parts.extend(seg_html for seg_html, _seg_tip in seg_tuple if seg_html)
        if not in_replay:
            if protocol_mode:
                sample_part = view.rate_text.split("|", 1)[0].replace("Samples:", "").strip()
                rate_short = sample_part
            else:
                rate_short = (
                    view.rate_text.replace("Groups: ", "")
                    .replace(" | Frames: ", "/")
                    .replace(" Hz/", "/")
                )
            if rate_short and rate_short != "--":
                parts.append(f'<b style="color:{t.soft};">{rate_short}</b>')
        if err_cnt > 0:
            parts.append(f'<span style="color:{t.red};font-weight:700;">Err {err_cnt}</span>')
        health_summary = " \u00b7 ".join(f"{k}={v}" for k, v in view.health.items()) or "ok"
        bitrate_suffix = f" \u00b7 {bitrate // 1000} kbit/s" if show_bitrate else ""
        tip_lines = [
            f"Status:     {view.status.label}",
            f"Source:     {source_short}{bitrate_suffix}",
            *(seg_tip for _seg_html, seg_tip in seg_tuple if seg_tip),
            f"Rate:       {view.rate_text}",
            f"Counters:   {view.loss_text} ({health_summary})",
            f"Control:    {control_status}",
            f"Recording:  {record_status}",
            "(Click for Protocol & Schema Info)",
        ]
        return sep.join(parts), tip_lines

    def _update_health_row(
        self,
        view: ViewSnapshot,
        *,
        record_status: str,
        control_status: str,
        now_mono: float | None = None,
    ) -> None:
        now = time.monotonic() if now_mono is None else now_mono
        if (now - self._last_health_update_mono) < 0.25 and self._last_health_text:
            return
        self._last_health_update_mono = now
        health_parts = [f"{k} {v}" for k, v in view.health.items()]
        health_parts.append(f"ctrl {control_status}")
        health_parts.append(f"{record_status}")
        health_txt = "  \u00b7  ".join(health_parts)
        if health_txt != self._last_health_text:
            self._last_health_text = health_txt
            self.health_row.set_full_text(health_txt)

    def _sync_disconnected_adapter_widget(
        self,
        *,
        visible: bool,
        target_summary: str = "",
    ) -> None:
        t = self._theme
        target_txt = target_summary.strip() if visible else ""
        show_adapter = bool(visible and target_txt)
        if show_adapter != self._last_adapter_visible:
            self._last_adapter_visible = show_adapter
            self.meta_label.setSizePolicy(
                QSizePolicy.Policy.Maximum if show_adapter else QSizePolicy.Policy.Ignored,
                QSizePolicy.Policy.Preferred,
            )
            self._row1.setStretchFactor(self.meta_label, 0 if show_adapter else 1)
            self._row1.setStretchFactor(self._tail_spacer, 1 if show_adapter else 0)
            self._adapter_sep.setVisible(show_adapter)
            self.adapter_label.setVisible(show_adapter)
            self._tail_spacer.setVisible(show_adapter)
        if not show_adapter:
            if self._last_adapter_html:
                self._last_adapter_html = ""
                self.adapter_label.clear()
                self.adapter_label.set_dynamic_tooltip("")
            return
        max_w = scaled_px(380)
        elided = self.adapter_label.fontMetrics().elidedText(
            target_txt, Qt.TextElideMode.ElideMiddle, max_w
        )
        unconfigured = "no adapter" in target_txt.lower() or "not set" in target_txt.lower()
        tone_col = t.amber if unconfigured else t.soft
        adapter_html = f'<span style="color:{tone_col};">{_html.escape(elided)}</span>'
        adapter_tip = (
            "No vehicle adapter configured.\nClick to open Connection Settings."
            if "no adapter" in target_txt.lower()
            else f"Configured adapter: {target_txt}\nClick to open Connection Settings."
        )
        if adapter_html != self._last_adapter_html:
            self._last_adapter_html = adapter_html
            self.adapter_label.setText(adapter_html)
        self.adapter_label.set_dynamic_tooltip(adapter_tip)

    def _build_disconnected_meta(
        self,
        view: ViewSnapshot,
        *,
        target_summary: str,
        record_status: str,
    ) -> tuple[str, list[str]]:
        t = self._theme
        target_txt = target_summary.strip()
        html = f'<span style="color:{t.muted};">Disconnected</span>'
        tip_lines = [
            f"Status:     {view.status.label}",
            *([f"Adapter:    {target_txt}"] if target_txt else []),
            f"Recording:  {record_status}",
            "(Click for Protocol & Schema Info)",
        ]
        return html, tip_lines

    def update_from_snapshot(  # noqa: PLR0913
        self,
        view: ViewSnapshot,
        *,
        record_status: str,
        raw_record_status: str,
        control_status: str,
        source_short: str = "CAN",
        target_summary: str = "",
        bitrate: int = 500_000,
        can_id: int | None = None,
        ui_rate: int = 20,
        watch_label: str = "",
        protocol_version: int | None = None,
        schema_crc: int | None = None,
        in_replay: bool = False,
        demo: bool = False,
        protocol_mode: bool = False,
        is_kline: bool = False,
        plugin_segments: Sequence[tuple[str, str]] = (),
        now_mono: float | None = None,
    ) -> None:
        del can_id, ui_rate, watch_label, protocol_version, schema_crc, raw_record_status
        t = self._theme
        if in_replay:
            short, tone = "FILE", "amber"
        elif demo and view.source_active:
            short, tone = "DEMO", "amber"
        elif not view.source_active:
            short, tone = "OFF", "red"
        elif protocol_mode:
            short, tone = "POLL", view.status.role
        else:
            short, tone = "CAN", view.status.role
        color = t.role_color(tone)
        badge_html = (
            f'<span style="color:{color};font-family:{MONO_CSS};'
            f'font-size:{scaled_px(10)}px;font-weight:700;">'
            f"\u25cf {short}</span>"
        )
        if badge_html != self._last_badge_html:
            self._last_badge_html = badge_html
            self.status_badge.setText(badge_html)

        seg_tuple = tuple(plugin_segments)
        now = time.monotonic() if now_mono is None else now_mono
        static_sig: tuple[object, ...] = (
            t.name,
            short,
            source_short,
            target_summary,
            int(bitrate),
            in_replay,
            demo,
            protocol_mode,
            is_kline,
            view.source_active,
            view.status.label,
            seg_tuple,
        )
        if (
            static_sig == self._last_meta_static_sig
            and self._last_meta_html
            and (now - self._last_meta_update_mono) < 0.25
        ):
            return
        self._last_meta_static_sig = static_sig
        self._last_meta_update_mono = now

        health_map = dict(view.health.items())
        raw_err = health_map.get("errors", health_map.get("err", health_map.get("malformed", 0)))
        err_cnt = int(raw_err) if isinstance(raw_err, (int, float)) else 0

        if not view.source_active and not in_replay:
            html, tip_lines = self._build_disconnected_meta(
                view,
                target_summary=target_summary,
                record_status=record_status,
            )
            self._sync_disconnected_adapter_widget(visible=True, target_summary=target_summary)
        else:
            html, tip_lines = self._build_connected_meta(
                view,
                source_short=source_short,
                bitrate=bitrate,
                in_replay=in_replay,
                demo=demo,
                protocol_mode=protocol_mode,
                is_kline=is_kline,
                seg_tuple=seg_tuple,
                err_cnt=err_cnt,
                record_status=record_status,
                control_status=control_status,
            )
            self._sync_disconnected_adapter_widget(visible=False)

        if html != self._last_meta_html:
            self._last_meta_html = html
            self.meta_label.setText(html)
        self.meta_label.set_dynamic_tooltip("\n".join(tip_lines))
        if self._expanded:
            self._update_health_row(
                view,
                record_status=record_status,
                control_status=control_status,
                now_mono=now,
            )


class ToastStack(QWidget):
    """Non-blocking toast notification stack anchored to bottom-right.

    Transient toasts auto-dismiss after ``duration_ms``; ``persistent=True``
    toasts stay visible until dismissed manually or via ``dismiss(toast_key)``.
    """

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, on=True)
        set_ui_id(self, "toast.stack")
        self._interactive_count = 0
        self._keyed_removers: dict[str, Callable[[], None]] = {}
        self._removers: list[Callable[[], None]] = []
        self._entries: list[tuple[QFrame, QLabel, QPushButton | None, QToolButton | None]] = []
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

    def clear(self) -> None:
        """Dismiss all active toasts through their lifecycle removers."""
        for remove_fn in list(self._removers):
            remove_fn()

    def _build_toast_frame(
        self,
        message: str,
        *,
        toast_key: str | None,
    ) -> tuple[QFrame, QHBoxLayout, QLabel]:
        frame = QFrame(self)
        frame.setObjectName("ToastItem")
        set_ui_id(frame, "toast.item")
        if toast_key is not None and toast_key != "":
            frame.setProperty("toast_key", toast_key)
        frame.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        box = QHBoxLayout(frame)
        box.setContentsMargins(10, 5, 8, 5)
        box.setSpacing(8)
        lbl = QLabel(message, frame)
        lbl.setTextFormat(Qt.TextFormat.PlainText)
        lbl.setWordWrap(True)
        lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        box.addWidget(lbl, 1)
        return frame, box, lbl

    def _add_toast_action_btn(  # noqa: PLR0913
        self,
        frame: QFrame,
        box: QHBoxLayout,
        label: str,
        on_action: Callable[[], None],
        remove_fn: Callable[[], None],
        *,
        dismiss_on_action: bool,
    ) -> QPushButton:
        action_btn = QPushButton(label, frame)
        action_btn.setObjectName("ToastActionBtn")
        set_ui_id(action_btn, "toast.action")
        action_btn.setFixedHeight(scaled_px(22))

        def _trigger() -> None:
            if dismiss_on_action:
                try:
                    on_action()
                finally:
                    remove_fn()
            else:
                on_action()

        action_btn.clicked.connect(_trigger)
        box.addWidget(action_btn)
        return action_btn

    def _make_toast_remover(
        self,
        frame: QFrame,
        entry_box: list[tuple[QFrame, QLabel, QPushButton | None, QToolButton | None]],
        *,
        active_key: str | None,
        interactive: bool,
    ) -> Callable[[], None]:
        removed = False

        def _remove() -> None:
            nonlocal removed
            if removed:
                return
            removed = True
            with contextlib.suppress(ValueError):
                self._removers.remove(_remove)
            if active_key is not None and self._keyed_removers.get(active_key) is _remove:
                self._keyed_removers.pop(active_key, None)
            if entry_box:
                with contextlib.suppress(ValueError):
                    self._entries.remove(entry_box[0])
            if interactive:
                self._interactive_count = max(0, self._interactive_count - 1)
                if self._interactive_count == 0:
                    self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, on=True)
            frame.hide()
            frame.setParent(None)
            frame.deleteLater()
            if self._layout.count() <= 1:
                self.hide()
            else:
                self.reposition()

        return _remove

    def _add_toast_close_btn(
        self,
        frame: QFrame,
        box: QHBoxLayout,
        remove_fn: Callable[[], None],
        *,
        on_dismiss: Callable[[], None] | None = None,
    ) -> QToolButton:
        close_btn = QToolButton(frame)
        close_btn.setObjectName("ToastCloseBtn")
        set_ui_id(close_btn, "toast.close")
        close_btn.setText("\u00d7")
        close_btn.setToolTip("Dismiss")
        close_sz = scaled_px(20)
        close_btn.setFixedSize(close_sz, close_sz)

        def _dismiss_clicked() -> None:
            try:
                if on_dismiss is not None:
                    on_dismiss()
            finally:
                remove_fn()

        close_btn.clicked.connect(_dismiss_clicked)
        box.addWidget(close_btn)
        return close_btn

    def push(  # noqa: PLR0913
        self,
        message: str,
        *,
        duration_ms: int = 3200,
        action_label: str | None = None,
        on_action: Callable[[], None] | None = None,
        on_dismiss: Callable[[], None] | None = None,
        persistent: bool = False,
        toast_key: str | None = None,
        dismiss_on_action: bool = True,
    ) -> None:
        active_key = toast_key if (toast_key is not None and toast_key != "") else None
        if active_key is not None:
            self.dismiss(active_key)

        frame, box, lbl = self._build_toast_frame(
            message,
            toast_key=active_key,
        )
        has_action = action_label is not None and action_label != "" and on_action is not None
        interactive = True
        entry_box: list[tuple[QFrame, QLabel, QPushButton | None, QToolButton | None]] = []
        remove_fn = self._make_toast_remover(
            frame,
            entry_box,
            active_key=active_key,
            interactive=interactive,
        )
        self._removers.append(remove_fn)
        if active_key is not None:
            self._keyed_removers[active_key] = remove_fn
        self._interactive_count += 1
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, on=False)

        action_btn: QPushButton | None = None
        if action_label is not None and action_label != "" and on_action is not None:
            action_btn = self._add_toast_action_btn(
                frame,
                box,
                action_label,
                on_action,
                remove_fn,
                dismiss_on_action=dismiss_on_action,
            )
        close_btn = self._add_toast_close_btn(frame, box, remove_fn, on_dismiss=on_dismiss)

        entry = (frame, lbl, action_btn, close_btn)
        entry_box.append(entry)
        self._entries.append(entry)
        self._layout.addWidget(frame)
        frame.show()
        self.show()
        self.reposition()
        if not persistent:
            delay = max(duration_ms, 5000 if has_action else duration_ms)
            QTimer.singleShot(delay, self, remove_fn)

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
        bottom_inset = 12
        footer = getattr(parent, "footer", None)
        if footer is not None and footer.isVisible():
            bottom_inset += footer.height()
        else:
            bottom_inset += 24
        replay_bar = getattr(parent, "replay_bar", None)
        if (
            replay_bar is not None
            and replay_bar.isVisible()
            and isinstance(parent, QMainWindow)
            and parent.toolBarArea(replay_bar) == Qt.ToolBarArea.BottomToolBarArea
        ):
            bottom_inset += replay_bar.height()
        right_inset = 16
        x = max(12, parent.width() - self.width() - right_inset)
        y = max(48, parent.height() - self.height() - bottom_inset)
        self.move(x, y)
        self.raise_()
