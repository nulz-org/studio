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
from tools.can_dashboard.qt_ui.theme import DARK_THEME, ThemeTokens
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
        self._events: tuple[EventRecord, ...] = ()
        self._dragging = False

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.update()

    def set_state(
        self,
        *,
        duration: float,
        position: float,
        loop_in: float | None,
        loop_out: float | None,
        events: tuple[EventRecord, ...],
    ) -> None:
        self._duration = max(0.0, float(duration))
        self._position = max(0.0, min(self._duration, float(position)))
        self._loop_in = loop_in
        self._loop_out = loop_out
        self._events = events
        self.update()

    def _track_rect(self) -> QRectF:
        pad = 8.0
        return QRectF(pad, 16.0, max(1.0, self.width() - 2 * pad), 6.0)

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
        if self._duration <= 0.0 or pos.y() > 18.0:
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
        painter.drawRoundedRect(track, 3.0, 3.0)

        # Loop IN..OUT overlay.
        if self._duration > 0.0 and (self._loop_in is not None or self._loop_out is not None):
            in_t = 0.0 if self._loop_in is None else self._loop_in
            out_t = self._duration if self._loop_out is None else self._loop_out
            x0 = self._time_to_x(in_t)
            x1 = self._time_to_x(out_t)
            loop_color = QColor(t.cyan)
            loop_color.setAlpha(70)
            painter.setBrush(loop_color)
            painter.drawRoundedRect(QRectF(x0, track.top(), max(2.0, x1 - x0), track.height()), 2.0, 2.0)

        # Progress fill.
        pos_x = self._time_to_x(self._position)
        painter.setBrush(QColor(t.cyan))
        painter.drawRoundedRect(
            QRectF(track.left(), track.top(), max(0.0, pos_x - track.left()), track.height()),
            3.0,
            3.0,
        )

        # Event pins above track.
        if self._duration > 0.0:
            for ev in self._events:
                px = self._time_to_x(ev.time)
                col = event_color(ev.kind, t)
                painter.setPen(QPen(col, 1.5))
                painter.drawLine(QPointF(px, 5.0), QPointF(px, track.top()))
                painter.setBrush(col)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawEllipse(QPointF(px, 5.0), 3.0, 3.0)

        # Playhead knob.
        painter.setBrush(QColor(t.text))
        painter.setPen(QPen(QColor(t.cyan), 1.5))
        painter.drawEllipse(QPointF(pos_x, track.center().y()), 5.0, 5.0)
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

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 4, 10, 4)
        outer.setSpacing(3)

        top = QHBoxLayout()
        top.setSpacing(6)

        self.play_btn = QToolButton()
        self.play_btn.setToolTip("Play / Pause (Space)")
        self.play_btn.clicked.connect(self.play_toggled.emit)
        top.addWidget(self.play_btn)

        self.loop_btn = QToolButton()
        self.loop_btn.setToolTip("Toggle loop region")
        self.loop_btn.setCheckable(True)
        self.loop_btn.clicked.connect(self.loop_toggled.emit)
        top.addWidget(self.loop_btn)

        self.in_btn = QToolButton()
        self.in_btn.setText("IN")
        self.in_btn.setToolTip("Set loop IN point (I)")
        self.in_btn.clicked.connect(self.mark_in_clicked.emit)
        top.addWidget(self.in_btn)

        self.out_btn = QToolButton()
        self.out_btn.setText("OUT")
        self.out_btn.setToolTip("Set loop OUT point (O)")
        self.out_btn.clicked.connect(self.mark_out_clicked.emit)
        top.addWidget(self.out_btn)

        self.speed_combo = QComboBox()
        for spd in SPEEDS:
            self.speed_combo.addItem(f"{spd:g}x", spd)
        self.speed_combo.setCurrentIndex(SPEEDS.index(1.0))
        self.speed_combo.currentIndexChanged.connect(self._on_speed_index)
        top.addWidget(self.speed_combo)

        self.events_btn = QToolButton()
        self.events_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.events_btn.setText("Events")
        self.events_btn.clicked.connect(self.events_clicked.emit)
        top.addWidget(self.events_btn)

        self.export_btn = QToolButton()
        self.export_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.export_btn.setText("Export Loop")
        self.export_btn.clicked.connect(self.export_clicked.emit)
        top.addWidget(self.export_btn)

        self.open_btn = QToolButton()
        self.open_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.open_btn.setText("Open")
        self.open_btn.clicked.connect(self.open_file_clicked.emit)
        top.addWidget(self.open_btn)

        self.file_label = QLabel("")
        self.file_label.setProperty("role", "muted")
        top.addWidget(self.file_label, 1)

        self.note_label = QLabel("")
        self.note_label.setProperty("role", "muted")
        top.addWidget(self.note_label)

        self.time_label = QLabel("0:00.0 / 0:00.0")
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
        self.scrubber.set_theme(theme)
        self._refresh_icons()

    def _refresh_icons(self) -> None:
        fg = self._theme.text
        self.play_btn.setIcon(render_icon("pause" if self._playing else "play", fg, 15))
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
        self._playing = playing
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
        self.time_label.setText(f"{format_replay_time(position)} / {format_replay_time(duration)}")
        self.events_btn.setText(f"Events ({len(events)})" if events else "Events")
        self._refresh_icons()
        self.scrubber.set_state(
            duration=duration,
            position=position,
            loop_in=loop_in,
            loop_out=loop_out,
            events=events,
        )
