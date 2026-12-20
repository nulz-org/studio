"""QPainter replay scrubber with inline event pins, IN-OUT loop overlay, and transport bar."""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QToolBar,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from nulz.controller import format_replay_time
from nulz.events import EventRecord
from nulz.qt_ui.icons import render_icon
from nulz.qt_ui.theme import DARK_THEME, MONO_CSS, ThemeTokens, scaled_px
from nulz.replay import SPEEDS, ReplayProgress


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
        self._pins_pixmap: QPixmap | None = None
        self._pins_key: tuple | None = None

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._last_sig = None
        self._pins_key = None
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
        ev_sig = (id(events), len(events))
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

        # Inline event pins directly on the track (cached in pixmap, deduplicated per pixel + kind).
        if self._duration > 0.0 and self._events:
            w, h = self.width(), self.height()
            dpr = max(1.0, float(self.devicePixelRatioF()))
            pins_key = (w, h, round(dpr, 2), t.name, round(self._duration, 3), id(self._events), len(self._events))
            if self._pins_pixmap is None or self._pins_key != pins_key:
                pw = max(1, int(round(w * dpr)))
                ph = max(1, int(round(h * dpr)))
                pm = self._pins_pixmap
                if pm is None or pm.width() != pw or pm.height() != ph or round(pm.devicePixelRatio(), 2) != round(dpr, 2):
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
                    frac = ev.time * inv_dur
                    if frac < 0.0:
                        frac = 0.0
                    elif frac > 1.0:
                        frac = 1.0
                    px = track_left + frac * track_w
                    pin_key = (int(round(px)), ev.kind)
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
            painter.drawPixmap(0, 0, self._pins_pixmap)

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
        from nulz.agent.types import UiAttachment, new_agent_id
        from nulz.qt_ui.agent.element_picker import build_replay_attachment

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


class _ReplayLoadProgressRail(QWidget):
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
        if abs(clamped - self._fraction) < 0.002 and (clamped > 0.0 or abs(pulse - self._pulse) < 0.02):
            return
        self._fraction = clamped
        self._pulse = pulse % 1.0
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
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
            painter.drawRoundedRect(QRectF(track.left(), track.top(), fill_w, track.height()), 2.0, 2.0)
        else:
            seg_w = max(24.0, track.width() * 0.18)
            x0 = track.left() + (track.width() - seg_w) * self._pulse
            painter.drawRoundedRect(QRectF(x0, track.top(), seg_w, track.height()), 2.0, 2.0)
        painter.end()


def _format_eta(seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    if sec < 60:
        return f"~{sec}s"
    return f"~{sec // 60}m {sec % 60:02d}s"


class ReplayTransportBar(QToolBar):
    """Native QToolBar hosting Replay transport controls and the single-rail event scrubber."""

    play_toggled = Signal()
    loop_toggled = Signal()
    mark_in_clicked = Signal()
    mark_out_clicked = Signal()
    speed_changed = Signal(float)
    seek_requested = Signal(float)
    events_clicked = Signal()
    export_clicked = Signal()
    open_file_clicked = Signal()
    cancel_load_clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__("Replay Transport", parent)
        self.setObjectName("ReplayTransportBar")
        self.setMovable(True)
        self.setFloatable(False)
        self.setAllowedAreas(
            Qt.ToolBarArea.BottomToolBarArea | Qt.ToolBarArea.TopToolBarArea
        )
        self._theme: ThemeTokens = DARK_THEME
        self._playing = False
        self._loading_mode = False
        self._empty_mode = False
        self._empty_mode_theme: str | None = None
        self._last_sync_sig: tuple | None = None
        self._last_load_sig: tuple | None = None
        self._last_btn_state_sig: tuple | None = None
        self._dividers: list[QFrame] = []

        container = QWidget(self)
        container.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        outer = QVBoxLayout(container)
        outer.setContentsMargins(6, 3, 6, 3)
        outer.setSpacing(3)

        self._transport_row = QWidget(container)
        top = QHBoxLayout(self._transport_row)
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(4)

        def _mk_btn(text: str = "", *, tip: str = "", checkable: bool = False) -> QToolButton:
            b = QToolButton(self._transport_row)
            b.setAutoRaise(False)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setCheckable(checkable)
            if text:
                b.setText(text)
            if tip:
                b.setToolTip(tip)
            return b

        self.play_btn = _mk_btn(tip="Play / Pause (Space)")
        self.play_btn.setIconSize(QSize(14, 14))
        self.play_btn.clicked.connect(self.play_toggled.emit)
        top.addWidget(self.play_btn)

        self.speed_combo = QComboBox(self._transport_row)
        self.speed_combo.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.speed_combo.setToolTip("Playback speed")
        for spd in SPEEDS:
            self.speed_combo.addItem(f"{spd:g}x", spd)
        self.speed_combo.setCurrentIndex(SPEEDS.index(1.0))
        self.speed_combo.currentIndexChanged.connect(self._on_speed_index)
        top.addWidget(self.speed_combo)

        top.addWidget(self._make_div())

        self.loop_btn = _mk_btn(tip="Toggle loop region", checkable=True)
        self.loop_btn.setIconSize(QSize(14, 14))
        self.loop_btn.clicked.connect(self.loop_toggled.emit)
        top.addWidget(self.loop_btn)

        self.in_btn = _mk_btn("IN", tip="Set loop IN point (I)", checkable=True)
        self.in_btn.clicked.connect(self.mark_in_clicked.emit)
        top.addWidget(self.in_btn)

        self.out_btn = _mk_btn("OUT", tip="Set loop OUT point (O)", checkable=True)
        self.out_btn.clicked.connect(self.mark_out_clicked.emit)
        top.addWidget(self.out_btn)

        top.addWidget(self._make_div())

        self.events_btn = _mk_btn(tip="Recorded events")
        self.events_btn.setIconSize(QSize(14, 14))
        self.events_btn.clicked.connect(self.events_clicked.emit)
        top.addWidget(self.events_btn)

        self.export_btn = _mk_btn(tip="Export loop interval")
        self.export_btn.setIconSize(QSize(14, 14))
        self.export_btn.clicked.connect(self.export_clicked.emit)
        top.addWidget(self.export_btn)

        top.addWidget(self._make_div())

        self.open_btn = _mk_btn("Open...", tip="Open recording file")
        self.open_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.open_btn.setIconSize(QSize(14, 14))
        self.open_btn.clicked.connect(self.open_file_clicked.emit)
        top.addWidget(self.open_btn)

        top.addStretch(1)

        self.file_label = QLabel("", self._transport_row)
        self.file_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px;")
        top.addWidget(self.file_label)

        self.note_label = QLabel("", self._transport_row)
        self.note_label.setProperty("role", "muted")
        self.note_label.hide()
        top.addWidget(self.note_label)

        self.region_label = QLabel("", self._transport_row)
        self.region_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px; padding: 0 4px;")
        self.region_label.hide()
        top.addWidget(self.region_label)

        self.time_label = QLabel("00:00.0 / 00:00.0", self._transport_row)
        self.time_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px; font-weight: 700;")
        top.addWidget(self.time_label)

        outer.addWidget(self._transport_row)

        self._loading_row = QWidget(container)
        load_lay = QHBoxLayout(self._loading_row)
        load_lay.setContentsMargins(0, 0, 0, 0)
        load_lay.setSpacing(8)

        self.load_badge = QLabel("LOADING", self._loading_row)
        load_lay.addWidget(self.load_badge)

        self.load_file_label = QLabel("", self._loading_row)
        load_lay.addWidget(self.load_file_label)

        self.load_detail_label = QLabel("", self._loading_row)
        load_lay.addWidget(self.load_detail_label, 1)

        self.load_eta_label = QLabel("0%", self._loading_row)
        load_lay.addWidget(self.load_eta_label)

        self.cancel_load_btn = QToolButton(self._loading_row)
        self.cancel_load_btn.setAutoRaise(False)
        self.cancel_load_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.cancel_load_btn.setText("Cancel")
        self.cancel_load_btn.setToolTip("Cancel loading replay file")
        self.cancel_load_btn.clicked.connect(self.cancel_load_clicked.emit)
        load_lay.addWidget(self.cancel_load_btn)
        self._loading_row.hide()
        outer.addWidget(self._loading_row)

        self.scrubber = ReplayScrubber(container)
        self.scrubber.seek_requested.connect(self.seek_requested.emit)
        outer.addWidget(self.scrubber)

        self.load_progress_rail = _ReplayLoadProgressRail(container)
        self.load_progress_rail.hide()
        outer.addWidget(self.load_progress_rail)

        self.addWidget(container)
        self.set_theme(DARK_THEME)

    def _reposition_window_toasts(self) -> None:
        win = self.window()
        toasts = getattr(win, "toasts", None)
        if toasts is not None and hasattr(toasts, "reposition"):
            toasts.reposition()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self._reposition_window_toasts)

    def hideEvent(self, event) -> None:
        super().hideEvent(event)
        QTimer.singleShot(0, self._reposition_window_toasts)

    def _make_div(self) -> QFrame:
        div = QFrame(self)
        div.setFrameShape(QFrame.Shape.NoFrame)
        div.setFixedSize(1, 16)
        self._dividers.append(div)
        return div

    def _on_speed_index(self, index: int) -> None:
        spd = self.speed_combo.itemData(index)
        if isinstance(spd, (int, float)):
            self.speed_changed.emit(float(spd))

    def set_theme(self, theme: ThemeTokens) -> None:
        self._theme = theme
        self._last_sync_sig = None
        self._last_load_sig = None
        self._last_btn_state_sig = None
        self._empty_mode_theme = None
        self.scrubber.set_theme(theme)
        self.load_progress_rail.set_theme(theme)
        fs10 = scaled_px(10)
        fs11 = scaled_px(11)
        for div in self._dividers:
            div.setFixedSize(1, scaled_px(16))
            div.setStyleSheet(f"background-color: {theme.line}; border: none;")
        self.speed_combo.setFixedHeight(scaled_px(26))
        self.file_label.setStyleSheet(f"color: {theme.soft}; font-family: {MONO_CSS}; font-size: {fs11}px;")
        self.time_label.setStyleSheet(
            f"color: {theme.text}; font-family: {MONO_CSS}; font-size: {fs11}px; font-weight: 700;"
        )
        self.load_badge.setStyleSheet(
            f"color: {theme.amber}; font-family: {MONO_CSS}; font-size: {fs10}px; font-weight: 700;"
        )
        self.load_file_label.setStyleSheet(
            f"color: {theme.text}; font-family: {MONO_CSS}; font-size: {fs11}px; font-weight: 600;"
        )
        self.load_detail_label.setStyleSheet(
            f"color: {theme.soft}; font-family: {MONO_CSS}; font-size: {fs11}px;"
        )
        self.load_eta_label.setStyleSheet(
            f"color: {theme.cyan}; font-family: {MONO_CSS}; font-size: {fs11}px; font-weight: 700;"
        )
        self._refresh_icons()

    def _set_loading_mode(self, loading: bool) -> None:
        if loading == self._loading_mode:
            return
        self._loading_mode = loading
        self._transport_row.setVisible(not loading)
        self.scrubber.setVisible(not loading)
        self._loading_row.setVisible(loading)
        self.load_progress_rail.setVisible(loading)

    def sync_loading(self, progress: ReplayProgress, now: float) -> None:
        """Display non-blocking replay load progress with stage, percentage, ETA, and Cancel."""
        self._set_loading_mode(True)
        frac = max(0.0, min(1.0, float(progress.fraction)))
        pct = int(round(frac * 100.0))
        elapsed = max(0.0, float(now) - float(progress.started_at))
        eta_text = ""
        if frac >= 0.03 and elapsed >= 0.4 and frac < 0.995:
            remaining = elapsed * (1.0 - frac) / frac
            eta_text = f" \u00b7 ETA {_format_eta(remaining)}"
        status_txt = f"{pct}%{eta_text}"
        sig = (progress.filename, progress.stage, progress.detail, status_txt, self._theme.name)
        if sig != self._last_load_sig:
            self._last_load_sig = sig
            self.load_file_label.setText(progress.filename)
            self.load_detail_label.setText(progress.detail)
            self.load_eta_label.setText(status_txt)
        self.load_progress_rail.set_progress(frac, pulse=(elapsed * 0.75) % 1.0)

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

    def _set_transport_enabled(self, enabled: bool) -> None:
        for w in (
            self.play_btn,
            self.speed_combo,
            self.loop_btn,
            self.in_btn,
            self.out_btn,
            self.events_btn,
            self.export_btn,
            self.scrubber,
        ):
            w.setEnabled(enabled)

    def sync_empty(self) -> None:
        """Display the idle replay bar before a file is chosen, allowing direct file open."""
        self._set_loading_mode(False)
        if self._empty_mode and self._empty_mode_theme == self._theme.name:
            return
        self._empty_mode = True
        self._empty_mode_theme = self._theme.name
        self._last_sync_sig = None
        self._last_btn_state_sig = None
        self._playing = False
        self._set_transport_enabled(False)
        self.open_btn.setText("Open Recording...")
        self.file_label.setText("No recording loaded")
        self.file_label.setToolTip("Open a .mlg, .trc, or .csv recording to begin replay")
        self.region_label.hide()
        self.time_label.setText("00:00.0 / 00:00.0")
        self.scrubber.set_state(
            duration=0.0,
            position=0.0,
            loop_in=None,
            loop_out=None,
            events=(),
            loop_enabled=False,
        )
        self._refresh_icons()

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
        self._set_loading_mode(False)
        if self._empty_mode:
            self._empty_mode = False
            self._set_transport_enabled(True)
            self.open_btn.setText("Open...")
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

            self.in_btn.blockSignals(True)
            self.in_btn.setChecked(loop_in is not None)
            self.in_btn.blockSignals(False)
            self.out_btn.blockSignals(True)
            self.out_btn.setChecked(loop_out is not None)
            self.out_btn.blockSignals(False)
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
