"""QPainter replay scrubber with inline event pins, IN-OUT loop overlay, and transport bar."""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPen
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from tools.can_dashboard.controller import format_replay_time
from tools.can_dashboard.events import EventRecord
from tools.can_dashboard.qt_ui.icons import render_icon
from tools.can_dashboard.qt_ui.theme import DARK_THEME, MONO_CSS, ThemeTokens, scaled_px
from tools.can_dashboard.replay import SPEEDS


def event_color(kind: str, theme: ThemeTokens) -> QColor:
    """Map an event kind to its semantic color."""
    if kind == "Knock":
        return QColor(theme.red)
    if kind == "MAP":
        return QColor(theme.cyan)
    if kind == "Rolling Launch":
        return QColor(theme.amber)
    return QColor(theme.green)


class ReplayScrubber(QWidget):
    """Single-rail QPainter timeline scrubber with inline event pins, progress fill, and IN-OUT marks."""

    seek_requested = Signal(float)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedHeight(18)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._open_context_menu)
        self._theme: ThemeTokens = DARK_THEME
        self._duration: float = 0.0
        self._position: float = 0.0
        self._loop_in: float | None = None
        self._loop_out: float | None = None
        self._loop_enabled: bool = False
        self._events: tuple[EventRecord, ...] = ()
        self._dragging = False
        self._last_sig: tuple | None = None

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._last_sig = None
        self.update()

    def set_state(
        self,
        *,
        duration: float,
        position: float,
        loop_in: float | None,
        loop_out: float | None,
        events: tuple[EventRecord, ...],
        loop_enabled: bool = True,
    ) -> None:
        dur = max(0.0, float(duration))
        pos = max(0.0, min(dur, float(position)))
        ev_sig = tuple((round(ev.time, 3), ev.kind, ev.label) for ev in events)
        sig = (round(dur, 3), round(pos, 3), loop_in, loop_out, bool(loop_enabled), ev_sig)
        if sig == self._last_sig:
            return
        self._last_sig = sig
        self._duration = dur
        self._position = pos
        self._loop_in = loop_in
        self._loop_out = loop_out
        self._loop_enabled = bool(loop_enabled)
        self._events = events
        self.update()

    def _track_rect(self) -> QRectF:
        pad = 4.0
        track_h = 4.0
        top = (self.height() - track_h) * 0.5
        return QRectF(pad, top, max(1.0, self.width() - 2 * pad), track_h)

    def _time_to_x(self, t: float) -> float:
        rect = self._track_rect()
        if self._duration <= 0.0:
            return rect.left()
        frac = max(0.0, min(1.0, t / self._duration))
        return rect.left() + frac * rect.width()

    def _x_to_time(self, x: float) -> float:
        rect = self._track_rect()
        if self._duration <= 0.0 or rect.width() <= 0.0:
            return 0.0
        frac = max(0.0, min(1.0, (x - rect.left()) / rect.width()))
        return frac * self._duration

    def _pin_at(self, pos: QPointF) -> EventRecord | None:
        if self._duration <= 0.0:
            return None
        best: EventRecord | None = None
        best_dist = 6.0
        for ev in self._events:
            px = self._time_to_x(ev.time)
            dist = abs(pos.x() - px)
            if dist <= best_dist:
                best_dist = dist
                best = ev
        return best

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        t = self._theme
        track = self._track_rect()
        cy = track.center().y()

        # Base rail.
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(t.raised))
        painter.drawRoundedRect(track, 2.0, 2.0)

        # Loop IN..OUT shaded region.
        has_loop = self._duration > 0.0 and (self._loop_in is not None or self._loop_out is not None)
        if has_loop:
            in_t = 0.0 if self._loop_in is None else self._loop_in
            out_t = self._duration if self._loop_out is None else self._loop_out
            x0 = self._time_to_x(in_t)
            x1 = self._time_to_x(out_t)
            loop_color = QColor(t.cyan if self._loop_enabled else t.muted)
            loop_color.setAlpha(70 if self._loop_enabled else 32)
            painter.setBrush(loop_color)
            painter.drawRoundedRect(QRectF(x0, track.top(), max(2.0, x1 - x0), track.height()), 1.5, 1.5)

        # Active cyan progress fill up to playhead.
        pos_x = self._time_to_x(self._position)
        fill_w = max(0.0, pos_x - track.left())
        if fill_w > 0.0:
            prog = QColor(t.cyan)
            prog.setAlpha(210)
            painter.setBrush(prog)
            painter.drawRoundedRect(QRectF(track.left(), track.top(), fill_w, track.height()), 2.0, 2.0)

        # Inline event pins directly on the track.
        if self._duration > 0.0:
            for ev in self._events:
                px = self._time_to_x(ev.time)
                col = event_color(ev.kind, t)
                painter.setPen(QPen(col, 2.0))
                painter.drawLine(QPointF(px, cy - 3.5), QPointF(px, cy + 3.5))

        # Loop IN / OUT crisp end-cap bars.
        if has_loop:
            in_t = 0.0 if self._loop_in is None else self._loop_in
            out_t = self._duration if self._loop_out is None else self._loop_out
            x0 = self._time_to_x(in_t)
            x1 = self._time_to_x(out_t)
            cap_col = QColor(t.cyan if self._loop_enabled else t.muted)
            painter.setPen(QPen(cap_col, 2.0))
            painter.drawLine(QPointF(x0, cy - 5.0), QPointF(x0, cy + 5.0))
            painter.drawLine(QPointF(x1, cy - 5.0), QPointF(x1, cy + 5.0))

        # Playhead thumb centered on the track.
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(t.cyan))
        painter.drawRoundedRect(QRectF(pos_x - 2.0, cy - 6.0, 4.0, 12.0), 1.5, 1.5)
        painter.end()

    def _open_context_menu(self, pos) -> None:
        agent_plugin = getattr(self.window(), "agent_plugin", None)
        if agent_plugin is None:
            return
        from PySide6.QtWidgets import QMenu
        from tools.can_dashboard.agent.types import UiAttachment, new_agent_id
        from tools.can_dashboard.qt_ui.agent.element_picker import build_replay_attachment

        menu = QMenu(self)
        pin = self._pin_at(QPointF(pos))
        if pin is not None:
            def _attach_event(ev=pin) -> None:
                att = UiAttachment(
                    id=new_agent_id("att"),
                    kind="event",
                    label=f"Event: {ev.kind} @{ev.time:.2f}s",
                    dedupe_key=f"event:{ev.kind}:{ev.time:.3f}",
                    payload={
                        "kind": ev.kind,
                        "time_s": round(float(ev.time), 3),
                        "label": ev.label,
                    },
                )
                agent_plugin.attach_to_chat(att)

            menu.addAction(
                f"Attach Event ({pin.kind} @{pin.time:.2f}s) to AI Chat",
                _attach_event,
            )

        def _attach_replay() -> None:
            att = build_replay_attachment(self.window())
            if att is not None:
                agent_plugin.attach_to_chat(att)

        menu.addAction("Attach Replay Range / Cursor to AI Chat", _attach_replay)
        menu.exec(self.mapToGlobal(pos))

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position()
            pin = self._pin_at(pos)
            if pin is not None:
                self.seek_requested.emit(pin.time)
                event.accept()
                return
            self._dragging = True
            self.seek_requested.emit(self._x_to_time(pos.x()))
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pos = event.position()
        if self._dragging:
            self.seek_requested.emit(self._x_to_time(pos.x()))
            event.accept()
            return
        pin = self._pin_at(pos)
        if pin is not None:
            tip = f"{pin.kind} \u00b7 {format_replay_time(pin.time)}\n{pin.label}"
            QToolTip.showText(event.globalPosition().toPoint(), tip, self)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            event.accept()
            return
        super().mouseReleaseEvent(event)


class ReplayTransportBar(QFrame):
    """Unified Replay transport strip matching the reference layout and single-rail scrubber."""

    play_toggled = Signal()
    loop_toggled = Signal()
    mark_in_clicked = Signal()
    mark_out_clicked = Signal()
    speed_changed = Signal(float)
    seek_requested = Signal(float)
    events_clicked = Signal()
    export_clicked = Signal()
    open_file_clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("ReplayTransportBar")
        self._theme: ThemeTokens = DARK_THEME
        self._playing = False
        self._last_sync_sig: tuple | None = None
        self._last_btn_state_sig: tuple | None = None
        self._dividers: list[QFrame] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 5, 10, 4)
        outer.setSpacing(4)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(5)

        self.play_btn = QToolButton(self)
        self.play_btn.setObjectName("IconBarBtn")
        self.play_btn.setFixedSize(24, 24)
        self.play_btn.setIconSize(QSize(14, 14))
        self.play_btn.setToolTip("Play / Pause (Space)")
        self.play_btn.clicked.connect(self.play_toggled.emit)
        top.addWidget(self.play_btn)

        self.speed_combo = QComboBox(self)
        self.speed_combo.setFixedSize(62, 24)
        self.speed_combo.setToolTip("Playback speed")
        for spd in SPEEDS:
            self.speed_combo.addItem(f"{spd:g}x", spd)
        self.speed_combo.setCurrentIndex(SPEEDS.index(1.0))
        self.speed_combo.currentIndexChanged.connect(self._on_speed_index)
        top.addWidget(self.speed_combo)

        top.addWidget(self._make_div())

        self.loop_btn = QToolButton(self)
        self.loop_btn.setObjectName("IconBarBtn")
        self.loop_btn.setFixedSize(24, 24)
        self.loop_btn.setIconSize(QSize(14, 14))
        self.loop_btn.setToolTip("Toggle loop region")
        self.loop_btn.setCheckable(True)
        self.loop_btn.clicked.connect(self.loop_toggled.emit)
        top.addWidget(self.loop_btn)

        self.in_btn = QToolButton(self)
        self.in_btn.setFixedHeight(24)
        self.in_btn.setText("IN")
        self.in_btn.setToolTip("Set loop IN point (I)")
        self.in_btn.clicked.connect(self.mark_in_clicked.emit)
        top.addWidget(self.in_btn)

        self.out_btn = QToolButton(self)
        self.out_btn.setFixedHeight(24)
        self.out_btn.setText("OUT")
        self.out_btn.setToolTip("Set loop OUT point (O)")
        self.out_btn.clicked.connect(self.mark_out_clicked.emit)
        top.addWidget(self.out_btn)

        self.region_label = QLabel("")
        self.region_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px; padding: 0 4px;")
        self.region_label.hide()
        top.addWidget(self.region_label)

        top.addWidget(self._make_div())

        self.events_btn = QToolButton(self)
        self.events_btn.setObjectName("IconBarBtn")
        self.events_btn.setFixedSize(24, 24)
        self.events_btn.setIconSize(QSize(14, 14))
        self.events_btn.setToolTip("Recorded events")
        self.events_btn.clicked.connect(self.events_clicked.emit)
        top.addWidget(self.events_btn)

        self.export_btn = QToolButton(self)
        self.export_btn.setObjectName("IconBarBtn")
        self.export_btn.setFixedSize(24, 24)
        self.export_btn.setIconSize(QSize(14, 14))
        self.export_btn.setToolTip("Export loop interval")
        self.export_btn.clicked.connect(self.export_clicked.emit)
        top.addWidget(self.export_btn)

        top.addStretch(1)

        self.file_label = QLabel("")
        self.file_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px;")
        top.addWidget(self.file_label)

        self.note_label = QLabel("")
        self.note_label.setProperty("role", "muted")
        self.note_label.hide()
        top.addWidget(self.note_label)

        self.open_btn = QToolButton(self)
        self.open_btn.setObjectName("IconBarBtn")
        self.open_btn.setFixedSize(24, 24)
        self.open_btn.setIconSize(QSize(14, 14))
        self.open_btn.setToolTip("Open recording file")
        self.open_btn.clicked.connect(self.open_file_clicked.emit)
        top.addWidget(self.open_btn)

        self.time_label = QLabel("00:00.0 / 00:00.0")
        self.time_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px; font-weight: 700;")
        top.addWidget(self.time_label)

        outer.addLayout(top)

        self.scrubber = ReplayScrubber(self)
        self.scrubber.seek_requested.connect(self.seek_requested.emit)
        outer.addWidget(self.scrubber)

        self.set_theme(DARK_THEME)

    def _make_div(self) -> QFrame:
        div = QFrame(self)
        div.setFrameShape(QFrame.Shape.VLine)
        div.setFixedSize(1, 14)
        self._dividers.append(div)
        return div

    def _on_speed_index(self, index: int) -> None:
        spd = self.speed_combo.itemData(index)
        if isinstance(spd, (int, float)):
            self.speed_changed.emit(float(spd))

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._last_sync_sig = None
        self._last_btn_state_sig = None
        self.scrubber.set_theme(theme)
        fs10 = scaled_px(10)
        fs11 = scaled_px(11)
        for div in self._dividers:
            div.setStyleSheet(f"background-color: {theme.line}; border: none;")
        in_out_css = (
            f"font-family: {MONO_CSS}; font-size: {fs10}px; font-weight: 700; "
            f"padding: 0 7px; min-height: 0px;"
        )
        self.in_btn.setStyleSheet(in_out_css)
        self.out_btn.setStyleSheet(in_out_css)
        self.speed_combo.setStyleSheet(
            f"font-family: {MONO_CSS}; font-size: {fs11}px; padding: 0 4px 0 7px; min-height: 0px;"
        )
        self.file_label.setStyleSheet(f"color: {theme.soft}; font-family: {MONO_CSS}; font-size: {fs11}px;")
        self.time_label.setStyleSheet(
            f"color: {theme.text}; font-family: {MONO_CSS}; font-size: {fs11}px; font-weight: 700;"
        )
        self._refresh_icons()

    def _refresh_icons(self) -> None:
        t = self._theme
        fg = t.soft
        ico_s = scaled_px(14)
        self.play_btn.setIcon(
            render_icon("pause" if self._playing else "play", t.cyan if self._playing else t.text, ico_s)
        )
        self.loop_btn.setIcon(render_icon("loop", t.cyan if self.loop_btn.isChecked() else fg, ico_s))
        self.events_btn.setIcon(render_icon("events", fg, ico_s))
        self.export_btn.setIcon(render_icon("exportUp", fg, ico_s))
        self.open_btn.setIcon(render_icon("folderOpen", fg, ico_s))

    def sync(
        self,
        *,
        filename: str,
        position: float,
        duration: float,
        playing: bool,
        loop: bool,
        loop_in: float | None,
        loop_out: float | None,
        speed: float,
        events: tuple[EventRecord, ...],
        note: str = "",
    ) -> None:
        sig = (
            filename,
            round(position, 2),
            round(duration, 2),
            bool(playing),
            bool(loop),
            loop_in,
            loop_out,
            speed,
            len(events),
            note,
            self._theme.name,
        )
        if sig == self._last_sync_sig:
            return
        self._last_sync_sig = sig
        self._playing = playing
        btn_sig = (bool(playing), bool(loop), loop_in is not None, loop_out is not None, self._theme.name)
        if btn_sig != self._last_btn_state_sig:
            self._last_btn_state_sig = btn_sig
            self.play_btn.setProperty("active", "true" if playing else "false")
            self.play_btn.style().unpolish(self.play_btn)
            self.play_btn.style().polish(self.play_btn)

            self.loop_btn.blockSignals(True)
            self.loop_btn.setChecked(loop)
            self.loop_btn.setProperty("active", "true" if loop else "false")
            self.loop_btn.style().unpolish(self.loop_btn)
            self.loop_btn.style().polish(self.loop_btn)
            self.loop_btn.blockSignals(False)

            self.in_btn.setProperty("active", "true" if loop_in is not None else "false")
            self.in_btn.style().unpolish(self.in_btn)
            self.in_btn.style().polish(self.in_btn)
            self.out_btn.setProperty("active", "true" if loop_out is not None else "false")
            self.out_btn.style().unpolish(self.out_btn)
            self.out_btn.style().polish(self.out_btn)
            self._refresh_icons()

        idx = self.speed_combo.findData(speed)
        if idx >= 0 and idx != self.speed_combo.currentIndex():
            self.speed_combo.blockSignals(True)
            self.speed_combo.setCurrentIndex(idx)
            self.speed_combo.blockSignals(False)

        display_name = f"{filename} \u00b7 {note}" if note else filename
        if self.file_label.text() != display_name:
            self.file_label.setText(display_name)
            self.file_label.setToolTip(display_name)
        if loop_in is not None or loop_out is not None:
            a = format_replay_time(0.0 if loop_in is None else loop_in)
            b = format_replay_time(duration if loop_out is None else loop_out)
            rtxt = f"{a}-{b}"
            if self.region_label.text() != rtxt or not self.region_label.isVisible():
                self.region_label.setText(rtxt)
                rcol = self._theme.cyan if loop else self._theme.muted
                self.region_label.setStyleSheet(f"color: {rcol}; font-family: {MONO_CSS}; font-size: 11px; padding: 0 4px;")
                self.region_label.show()
        elif self.region_label.isVisible():
            self.region_label.setText("")
            self.region_label.hide()
        self.time_label.setText(f"{format_replay_time(position)} / {format_replay_time(duration)}")
        self.events_btn.setToolTip(f"Recorded events ({len(events)})" if events else "Recorded events")
        self.scrubber.set_state(
            duration=duration,
            position=position,
            loop_in=loop_in,
            loop_out=loop_out,
            events=events,
            loop_enabled=loop,
        )
