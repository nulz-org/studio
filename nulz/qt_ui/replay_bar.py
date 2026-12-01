"""QPainter replay scrubber with IN-OUT loop overlay and clickable event pins."""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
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
from tools.can_dashboard.qt_ui.theme import DARK_THEME, MONO_CSS, ThemeTokens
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
    """Pure-QPainter timeline scrubber with IN-OUT range shading and event pins."""

    seek_requested = Signal(float)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumHeight(30)
        self.setMaximumHeight(34)
        self.setMouseTracking(True)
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
        sig = (round(dur, 3), round(pos, 3), loop_in, loop_out, bool(loop_enabled), len(events))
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
        pad = 6.0
        return QRectF(pad, 6.0, max(1.0, self.width() - 2 * pad), 6.0)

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
        if self._duration <= 0.0 or pos.y() < 12.0:
            return None
        best: EventRecord | None = None
        best_dist = 7.0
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

        # Base track.
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(t.raised))
        painter.drawRoundedRect(track, 2.0, 2.0)

        # Loop IN..OUT overlay.
        if self._duration > 0.0 and (self._loop_in is not None or self._loop_out is not None):
            in_t = 0.0 if self._loop_in is None else self._loop_in
            out_t = self._duration if self._loop_out is None else self._loop_out
            x0 = self._time_to_x(in_t)
            x1 = self._time_to_x(out_t)
            loop_color = QColor(t.cyan if self._loop_enabled else t.muted)
            loop_color.setAlpha(65 if self._loop_enabled else 28)
            painter.setBrush(loop_color)
            painter.drawRect(QRectF(x0, track.top(), max(2.0, x1 - x0), track.height()))
            painter.setPen(QPen(QColor(t.cyan if self._loop_enabled else t.muted), 1.2))
            painter.drawLine(QPointF(x0, track.top() - 1.0), QPointF(x0, track.bottom() + 1.0))
            painter.drawLine(QPointF(x1, track.top() - 1.0), QPointF(x1, track.bottom() + 1.0))

        # Progress fill.
        pos_x = self._time_to_x(self._position)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(t.line))
        painter.drawRect(QRectF(track.left(), track.top(), max(0.0, pos_x - track.left()), track.height()))

        # Prototype rectangular playhead thumb.
        painter.setBrush(QColor(t.cyan))
        painter.drawRoundedRect(QRectF(pos_x - 2.5, track.top() - 3.0, 5.0, track.height() + 6.0), 1.5, 1.5)

        # Event rail ticks along lower track (matches prototype .event-rail).
        rail_y = track.bottom() + 6.0
        painter.setPen(QPen(QColor(t.thin), 1.0))
        painter.drawLine(QPointF(track.left(), rail_y), QPointF(track.right(), rail_y))
        if self._duration > 0.0:
            for ev in self._events:
                px = self._time_to_x(ev.time)
                col = event_color(ev.kind, t)
                painter.setPen(QPen(col, 2.0))
                painter.drawLine(QPointF(px, rail_y - 4.0), QPointF(px, rail_y + 4.0))
        painter.end()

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
            tip = f"{pin.kind} · {format_replay_time(pin.time)}\n{pin.label}"
            QToolTip.showText(event.globalPosition().toPoint(), tip, self)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            event.accept()
            return
        super().mouseReleaseEvent(event)


class ReplayTransportBar(QFrame):
    """Unified Replay transport strip with scrubber, event pins, speed, and loop actions."""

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

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 4, 10, 4)
        outer.setSpacing(3)

        top = QHBoxLayout()
        top.setSpacing(4)

        self.play_btn = QToolButton()
        self.play_btn.setFixedSize(24, 24)
        self.play_btn.setToolTip("Play / Pause (Space)")
        self.play_btn.clicked.connect(self.play_toggled.emit)
        top.addWidget(self.play_btn)

        self.speed_combo = QComboBox()
        self.speed_combo.setFixedHeight(24)
        for spd in SPEEDS:
            self.speed_combo.addItem(f"{spd:g}x", spd)
        self.speed_combo.setCurrentIndex(SPEEDS.index(1.0))
        self.speed_combo.currentIndexChanged.connect(self._on_speed_index)
        top.addWidget(self.speed_combo)

        top.addSpacing(4)

        self.loop_btn = QToolButton()
        self.loop_btn.setFixedSize(24, 24)
        self.loop_btn.setToolTip("Toggle loop region")
        self.loop_btn.setCheckable(True)
        self.loop_btn.clicked.connect(self.loop_toggled.emit)
        top.addWidget(self.loop_btn)

        self.in_btn = QToolButton()
        self.in_btn.setFixedHeight(24)
        self.in_btn.setText("IN")
        self.in_btn.setToolTip("Set loop IN point (I)")
        self.in_btn.clicked.connect(self.mark_in_clicked.emit)
        top.addWidget(self.in_btn)

        self.out_btn = QToolButton()
        self.out_btn.setFixedHeight(24)
        self.out_btn.setText("OUT")
        self.out_btn.setToolTip("Set loop OUT point (O)")
        self.out_btn.clicked.connect(self.mark_out_clicked.emit)
        top.addWidget(self.out_btn)

        self.region_label = QLabel("")
        self.region_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px;")
        top.addWidget(self.region_label)

        top.addSpacing(4)

        self.events_btn = QToolButton()
        self.events_btn.setFixedSize(24, 24)
        self.events_btn.setToolTip("Recorded events")
        self.events_btn.clicked.connect(self.events_clicked.emit)
        top.addWidget(self.events_btn)

        self.export_btn = QToolButton()
        self.export_btn.setFixedSize(24, 24)
        self.export_btn.setToolTip("Export loop interval")
        self.export_btn.clicked.connect(self.export_clicked.emit)
        top.addWidget(self.export_btn)

        top.addStretch(1)

        self.file_label = QLabel("")
        self.file_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px;")
        top.addWidget(self.file_label)

        self.note_label = QLabel("")
        self.note_label.setProperty("role", "muted")
        top.addWidget(self.note_label)

        self.open_btn = QToolButton()
        self.open_btn.setFixedSize(24, 24)
        self.open_btn.setToolTip("Open recording file")
        self.open_btn.clicked.connect(self.open_file_clicked.emit)
        top.addWidget(self.open_btn)

        self.time_label = QLabel("00:00.0 / 00:00.0")
        self.time_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px; font-weight: 600;")
        top.addWidget(self.time_label)

        outer.addLayout(top)

        self.scrubber = ReplayScrubber(self)
        self.scrubber.seek_requested.connect(self.seek_requested.emit)
        outer.addWidget(self.scrubber)

        self.set_theme(DARK_THEME)

    def _on_speed_index(self, index: int) -> None:
        spd = self.speed_combo.itemData(index)
        if isinstance(spd, (int, float)):
            self.speed_changed.emit(float(spd))

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._last_sync_sig = None
        self.scrubber.set_theme(theme)
        self._refresh_icons()

    def _refresh_icons(self) -> None:
        fg = self._theme.text
        self.play_btn.setIcon(
            render_icon("pause" if self._playing else "play", self._theme.cyan if self._playing else fg, 15)
        )
        self.loop_btn.setIcon(render_icon("loop", self._theme.cyan if self.loop_btn.isChecked() else fg, 15))
        self.events_btn.setIcon(render_icon("events", fg, 14))
        self.export_btn.setIcon(render_icon("export", fg, 14))
        self.open_btn.setIcon(render_icon("folderOpen", fg, 14))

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

        idx = self.speed_combo.findData(speed)
        if idx >= 0 and idx != self.speed_combo.currentIndex():
            self.speed_combo.blockSignals(True)
            self.speed_combo.setCurrentIndex(idx)
            self.speed_combo.blockSignals(False)

        self.file_label.setText(filename)
        self.note_label.setText(note)
        if loop_in is not None or loop_out is not None:
            a = format_replay_time(0.0 if loop_in is None else loop_in)
            b = format_replay_time(duration if loop_out is None else loop_out)
            self.region_label.setText(f"{a}-{b}")
            rcol = self._theme.cyan if loop else self._theme.muted
            self.region_label.setStyleSheet(f"color: {rcol}; font-family: {MONO_CSS}; font-size: 11px;")
        else:
            self.region_label.setText("")
        self.time_label.setText(f"{format_replay_time(position)} / {format_replay_time(duration)}")
        self.events_btn.setToolTip(f"Recorded events ({len(events)})" if events else "Recorded events")
        self._refresh_icons()
        self.scrubber.set_state(
            duration=duration,
            position=position,
            loop_in=loop_in,
            loop_out=loop_out,
            events=events,
            loop_enabled=loop,
        )
