"""QPainter replay scrubber with inline event pins and load progress rail."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPaintEvent, QPen, QPixmap
from PySide6.QtWidgets import QMenu, QToolTip, QWidget

from nulz.agent.types import UiAttachment, new_agent_id
from nulz.controller import format_replay_time
from nulz.qt_ui.theme import DARK_THEME, ThemeTokens

if TYPE_CHECKING:
    from nulz.events import EventRecord


def event_color(kind: str, theme: ThemeTokens) -> QColor:
    """Map an event kind to its semantic color, with deterministic palette fallback."""
    norm = str(kind or "").strip().lower()
    if norm in ("knock", "alert", "fault", "error"):
        return QColor(theme.red)
    if norm in ("threshold", "warning", "warn"):
        return QColor(theme.amber)
    if norm in ("manual", "marker", "mark"):
        return QColor(theme.green)
    if norm == "map":
        return QColor(theme.cyan)
    palette = (
        theme.trace_cyan,
        theme.trace_blue,
        theme.trace_violet,
        theme.trace_orange,
        theme.trace_yellow,
        theme.trace_green,
    )
    digest = sum((idx + 1) * ord(ch) for idx, ch in enumerate(norm))
    return QColor(palette[digest % len(palette)])


def format_eta(seconds: float) -> str:
    sec = max(0, round(seconds))
    if sec < 60:
        return f"~{sec}s"
    return f"~{sec // 60}m {sec % 60:02d}s"


class ReplayScrubber(QWidget):
    """Single-rail QPainter timeline scrubber with inline event pins and IN-OUT marks."""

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
        self._last_sig: tuple[object, ...] | None = None
        self._pins_pixmap: QPixmap | None = None
        self._pins_key: tuple[object, ...] | None = None

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._last_sig = None
        self._pins_key = None
        self.update()

    def set_state(  # noqa: PLR0913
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
        ev_sig = (id(events), len(events))
        sig: tuple[object, ...] = (
            round(dur, 3),
            round(pos, 3),
            loop_in,
            loop_out,
            bool(loop_enabled),
            ev_sig,
        )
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

    def _ensure_pins_pixmap(self, track: QRectF, cy: float) -> QPixmap:
        t = self._theme
        w, h = self.width(), self.height()
        dpr = max(1.0, float(self.devicePixelRatioF()))
        pins_key: tuple[object, ...] = (
            w,
            h,
            round(dpr, 2),
            t.name,
            round(self._duration, 3),
            id(self._events),
            len(self._events),
        )
        if self._pins_pixmap is not None and self._pins_key == pins_key:
            return self._pins_pixmap

        pw = max(1, round(w * dpr))
        ph = max(1, round(h * dpr))
        pm = self._pins_pixmap
        if (
            pm is None
            or pm.width() != pw
            or pm.height() != ph
            or round(pm.devicePixelRatio(), 2) != round(dpr, 2)
        ):
            pm = QPixmap(pw, ph)
            pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.GlobalColor.transparent)
        pp = QPainter(pm)
        track_left = track.left()
        track_w = track.width()
        inv_dur = 1.0 / self._duration
        seen_pins: set[tuple[int, str]] = set()
        pens_by_kind: dict[str, QPen] = {}
        for ev in self._events:
            frac = max(0.0, min(1.0, ev.time * inv_dur))
            px = track_left + frac * track_w
            pin_key = (round(px), ev.kind)
            if pin_key in seen_pins:
                continue
            seen_pins.add(pin_key)
            pen = pens_by_kind.get(ev.kind)
            if pen is None:
                pen = QPen(event_color(ev.kind, t), 2.0)
                pens_by_kind[ev.kind] = pen
            pp.setPen(pen)
            pp.drawLine(QPointF(px, cy - 3.5), QPointF(px, cy + 3.5))
        pp.end()
        self._pins_pixmap = pm
        self._pins_key = pins_key
        return pm

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, on=True)
        t = self._theme
        track = self._track_rect()
        cy = track.center().y()

        # Base rail.
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(t.raised))
        painter.drawRoundedRect(track, 2.0, 2.0)

        # Loop IN..OUT shaded region.
        has_loop = self._duration > 0.0 and (
            self._loop_in is not None or self._loop_out is not None
        )
        if has_loop:
            in_t = 0.0 if self._loop_in is None else self._loop_in
            out_t = self._duration if self._loop_out is None else self._loop_out
            x0 = self._time_to_x(in_t)
            x1 = self._time_to_x(out_t)
            loop_color = QColor(t.cyan if self._loop_enabled else t.muted)
            loop_color.setAlpha(70 if self._loop_enabled else 32)
            painter.setBrush(loop_color)
            painter.drawRoundedRect(
                QRectF(x0, track.top(), max(2.0, x1 - x0), track.height()), 1.5, 1.5
            )

        # Active cyan progress fill up to playhead.
        pos_x = self._time_to_x(self._position)
        fill_w = max(0.0, pos_x - track.left())
        if fill_w > 0.0:
            prog = QColor(t.cyan)
            prog.setAlpha(210)
            painter.setBrush(prog)
            painter.drawRoundedRect(
                QRectF(track.left(), track.top(), fill_w, track.height()), 2.0, 2.0
            )

        # Inline event pins directly on the track.
        if self._duration > 0.0 and self._events:
            painter.drawPixmap(0, 0, self._ensure_pins_pixmap(track, cy))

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

    def _open_context_menu(self, pos: QPoint) -> None:
        win = self.window()
        agent_plugin = getattr(win, "agent_plugin", None)
        if agent_plugin is None:
            return
        from nulz.qt_ui.agent.element_picker import (  # noqa: PLC0415
            build_replay_attachment,
        )

        menu = QMenu(self)
        pin = self._pin_at(QPointF(pos))
        if pin is not None:

            def _attach_event(ev: EventRecord = pin) -> None:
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
            att = build_replay_attachment(win)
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


class ReplayLoadProgressRail(QWidget):
    """Single-rail QPainter progress bar matching ReplayScrubber geometry during log load."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedHeight(18)
        self._theme: ThemeTokens = DARK_THEME
        self._fraction: float = 0.0
        self._pulse: float = 0.0

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self.update()

    def set_progress(self, fraction: float, pulse: float = 0.0) -> None:
        clamped = max(0.0, min(1.0, float(fraction)))
        if abs(clamped - self._fraction) < 0.002 and (
            clamped > 0.0 or abs(pulse - self._pulse) < 0.02
        ):
            return
        self._fraction = clamped
        self._pulse = pulse % 1.0
        self.update()

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, on=True)
        t = self._theme
        pad = 4.0
        track_h = 4.0
        top = (self.height() - track_h) * 0.5
        track = QRectF(pad, top, max(1.0, self.width() - 2 * pad), track_h)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(t.raised))
        painter.drawRoundedRect(track, 2.0, 2.0)

        fill = QColor(t.cyan)
        fill.setAlpha(220)
        painter.setBrush(fill)
        if self._fraction > 0.0:
            fill_w = max(2.0, track.width() * self._fraction)
            painter.drawRoundedRect(
                QRectF(track.left(), track.top(), fill_w, track.height()), 2.0, 2.0
            )
        else:
            seg_w = max(24.0, track.width() * 0.18)
            x0 = track.left() + (track.width() - seg_w) * self._pulse
            painter.drawRoundedRect(QRectF(x0, track.top(), seg_w, track.height()), 2.0, 2.0)
        painter.end()
