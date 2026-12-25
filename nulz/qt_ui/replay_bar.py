"""QPainter replay scrubber with inline event pins, IN-OUT loop overlay, and transport bar."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from nulz.controller import format_replay_time
from nulz.qt_ui._replay_scrubber import (
    ReplayLoadProgressRail,
    ReplayScrubber,
    event_color,
    format_eta,
)
from nulz.qt_ui.icons import render_icon
from nulz.qt_ui.theme import DARK_THEME, MONO_CSS, ThemeTokens, scaled_px
from nulz.qt_ui.ui_ids import set_ui_ids
from nulz.replay import SPEEDS, ReplayProgress

if TYPE_CHECKING:
    from PySide6.QtGui import QHideEvent, QShowEvent

    from nulz.events import EventRecord

__all__ = ["ReplayScrubber", "ReplayTransportBar", "event_color"]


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
        self.setAllowedAreas(Qt.ToolBarArea.BottomToolBarArea | Qt.ToolBarArea.TopToolBarArea)
        self._theme: ThemeTokens = DARK_THEME
        self._playing = False
        self._loading_mode = False
        self._empty_mode = False
        self._empty_mode_theme: str | None = None
        self._last_sync_sig: tuple[object, ...] | None = None
        self._last_load_sig: tuple[object, ...] | None = None
        self._last_btn_state_sig: tuple[object, ...] | None = None
        self._dividers: list[QFrame] = []

        container = QWidget(self)
        container.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        outer = QVBoxLayout(container)
        outer.setContentsMargins(6, 3, 6, 3)
        outer.setSpacing(3)

        self._transport_row = self._build_transport_row(container)
        outer.addWidget(self._transport_row)

        self._loading_row = self._build_loading_row(container)
        self._loading_row.hide()
        outer.addWidget(self._loading_row)

        self.scrubber = ReplayScrubber(container)
        self.scrubber.seek_requested.connect(self.seek_requested.emit)
        outer.addWidget(self.scrubber)

        self.load_progress_rail = ReplayLoadProgressRail(container)
        self.load_progress_rail.hide()
        outer.addWidget(self.load_progress_rail)

        self.addWidget(container)
        set_ui_ids(
            (
                (self, "replay.bar"),
                (self._transport_row, "replay.row.transport"),
                (self._loading_row, "replay.row.loading"),
                (self.scrubber, "replay.scrubber"),
                (self.load_progress_rail, "replay.load_rail"),
                (self.play_btn, "replay.play"),
                (self.speed_combo, "replay.speed"),
                (self.loop_btn, "replay.loop"),
                (self.in_btn, "replay.in"),
                (self.out_btn, "replay.out"),
                (self.events_btn, "replay.events"),
                (self.export_btn, "replay.export"),
                (self.open_btn, "replay.open"),
                (self.file_label, "replay.file"),
                (self.note_label, "replay.note"),
                (self.region_label, "replay.region"),
                (self.time_label, "replay.time"),
                (self.load_badge, "replay.load_badge"),
                (self.load_file_label, "replay.load_file"),
                (self.load_detail_label, "replay.load_detail"),
                (self.load_eta_label, "replay.load_eta"),
                (self.cancel_load_btn, "replay.cancel_load"),
            )
        )
        self.set_theme(DARK_THEME)

    def _mk_transport_btn(
        self,
        parent: QWidget,
        text: str = "",
        *,
        tip: str = "",
        checkable: bool = False,
    ) -> QToolButton:
        b = QToolButton(parent)
        b.setAutoRaise(False)
        b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        b.setCheckable(checkable)
        if text:
            b.setText(text)
        if tip:
            b.setToolTip(tip)
        return b

    def _build_transport_row(self, parent: QWidget) -> QWidget:
        row = QWidget(parent)
        top = QHBoxLayout(row)
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(4)

        self.play_btn = self._mk_transport_btn(row, tip="Play / Pause (Space)")
        self.play_btn.setIconSize(QSize(14, 14))
        self.play_btn.clicked.connect(self.play_toggled.emit)
        top.addWidget(self.play_btn)

        self.speed_combo = QComboBox(row)
        self.speed_combo.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.speed_combo.setToolTip("Playback speed")
        for spd in SPEEDS:
            self.speed_combo.addItem(f"{spd:g}x", spd)
        self.speed_combo.setCurrentIndex(SPEEDS.index(1.0))
        self.speed_combo.currentIndexChanged.connect(self._on_speed_index)
        top.addWidget(self.speed_combo)

        top.addWidget(self._make_div())
        self._add_loop_and_file_buttons(row, top)
        top.addStretch(1)
        self._build_transport_labels(row, top)
        return row

    def _add_loop_and_file_buttons(self, row: QWidget, top: QHBoxLayout) -> None:
        self.loop_btn = self._mk_transport_btn(row, tip="Toggle loop region", checkable=True)
        self.loop_btn.setIconSize(QSize(14, 14))
        self.loop_btn.clicked.connect(self.loop_toggled.emit)
        top.addWidget(self.loop_btn)

        self.in_btn = self._mk_transport_btn(row, "IN", tip="Set loop IN point (I)", checkable=True)
        self.in_btn.clicked.connect(self.mark_in_clicked.emit)
        top.addWidget(self.in_btn)

        self.out_btn = self._mk_transport_btn(
            row, "OUT", tip="Set loop OUT point (O)", checkable=True
        )
        self.out_btn.clicked.connect(self.mark_out_clicked.emit)
        top.addWidget(self.out_btn)

        top.addWidget(self._make_div())

        self.events_btn = self._mk_transport_btn(row, tip="Recorded events")
        self.events_btn.setIconSize(QSize(14, 14))
        self.events_btn.clicked.connect(self.events_clicked.emit)
        top.addWidget(self.events_btn)

        self.export_btn = self._mk_transport_btn(row, tip="Export loop interval")
        self.export_btn.setIconSize(QSize(14, 14))
        self.export_btn.clicked.connect(self.export_clicked.emit)
        top.addWidget(self.export_btn)

        top.addWidget(self._make_div())

        self.open_btn = self._mk_transport_btn(row, "Open...", tip="Open recording file")
        self.open_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.open_btn.setIconSize(QSize(14, 14))
        self.open_btn.clicked.connect(self.open_file_clicked.emit)
        top.addWidget(self.open_btn)

    def _build_transport_labels(self, row: QWidget, top: QHBoxLayout) -> None:
        self.file_label = QLabel("", row)
        self.file_label.setStyleSheet(f"font-family: {MONO_CSS}; font-size: 11px;")
        top.addWidget(self.file_label)

        self.note_label = QLabel("", row)
        self.note_label.setProperty("role", "muted")
        self.note_label.hide()
        top.addWidget(self.note_label)

        self.region_label = QLabel("", row)
        self.region_label.setStyleSheet(
            f"font-family: {MONO_CSS}; font-size: 11px; padding: 0 4px;"
        )
        self.region_label.hide()
        top.addWidget(self.region_label)

        self.time_label = QLabel("00:00.0 / 00:00.0", row)
        self.time_label.setStyleSheet(
            f"font-family: {MONO_CSS}; font-size: 11px; font-weight: 700;"
        )
        top.addWidget(self.time_label)

    def _build_loading_row(self, parent: QWidget) -> QWidget:
        row = QWidget(parent)
        load_lay = QHBoxLayout(row)
        load_lay.setContentsMargins(0, 0, 0, 0)
        load_lay.setSpacing(8)

        self.load_badge = QLabel("LOADING", row)
        load_lay.addWidget(self.load_badge)

        self.load_file_label = QLabel("", row)
        load_lay.addWidget(self.load_file_label)

        self.load_detail_label = QLabel("", row)
        load_lay.addWidget(self.load_detail_label, 1)

        self.load_eta_label = QLabel("0%", row)
        load_lay.addWidget(self.load_eta_label)

        self.cancel_load_btn = QToolButton(row)
        self.cancel_load_btn.setAutoRaise(False)
        self.cancel_load_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.cancel_load_btn.setText("Cancel")
        self.cancel_load_btn.setToolTip("Cancel loading replay file")
        self.cancel_load_btn.clicked.connect(self.cancel_load_clicked.emit)
        load_lay.addWidget(self.cancel_load_btn)
        return row

    def _reposition_window_toasts(self) -> None:
        win = self.window()
        toasts = getattr(win, "toasts", None)
        if toasts is not None and hasattr(toasts, "reposition"):
            toasts.reposition()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self._reposition_window_toasts)

    def hideEvent(self, event: QHideEvent) -> None:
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
        self.file_label.setStyleSheet(
            f"color: {theme.soft}; font-family: {MONO_CSS}; font-size: {fs11}px;"
        )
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

    def _set_loading_mode(self, *, loading: bool) -> None:
        if loading == self._loading_mode:
            return
        self._loading_mode = loading
        self._transport_row.setVisible(not loading)
        self.scrubber.setVisible(not loading)
        self._loading_row.setVisible(loading)
        self.load_progress_rail.setVisible(loading)

    def sync_loading(self, progress: ReplayProgress, now: float) -> None:
        """Display non-blocking replay load progress with stage, percentage, ETA, and Cancel."""
        self._set_loading_mode(loading=True)
        frac = max(0.0, min(1.0, float(progress.fraction)))
        pct = round(frac * 100.0)
        elapsed = max(0.0, float(now) - float(progress.started_at))
        eta_text = ""
        if frac >= 0.03 and elapsed >= 0.4 and frac < 0.995:
            remaining = elapsed * (1.0 - frac) / frac
            eta_text = f" \u00b7 ETA {format_eta(remaining)}"
        status_txt = f"{pct}%{eta_text}"
        sig: tuple[object, ...] = (
            progress.filename,
            progress.stage,
            progress.detail,
            status_txt,
            self._theme.name,
        )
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
            render_icon(
                "pause" if self._playing else "play",
                t.cyan if self._playing else t.text,
                ico_s,
            )
        )
        self.loop_btn.setIcon(
            render_icon("loop", t.cyan if self.loop_btn.isChecked() else fg, ico_s)
        )
        self.events_btn.setIcon(render_icon("events", fg, ico_s))
        self.export_btn.setIcon(render_icon("exportUp", fg, ico_s))
        self.open_btn.setIcon(render_icon("folderOpen", fg, ico_s))

    def _set_transport_enabled(self, *, enabled: bool) -> None:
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
        self._set_loading_mode(loading=False)
        if self._empty_mode and self._empty_mode_theme == self._theme.name:
            return
        self._empty_mode = True
        self._empty_mode_theme = self._theme.name
        self._last_sync_sig = None
        self._last_btn_state_sig = None
        self._playing = False
        self._set_transport_enabled(enabled=False)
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

    def _sync_button_states(
        self,
        *,
        playing: bool,
        loop: bool,
        loop_in: float | None,
        loop_out: float | None,
    ) -> None:
        btn_sig: tuple[object, ...] = (
            bool(playing),
            bool(loop),
            loop_in is not None,
            loop_out is not None,
            self._theme.name,
        )
        if btn_sig == self._last_btn_state_sig:
            return
        self._last_btn_state_sig = btn_sig
        self.play_btn.setProperty("active", "true" if playing else "false")
        self.play_btn.style().unpolish(self.play_btn)
        self.play_btn.style().polish(self.play_btn)

        with QSignalBlocker(self.loop_btn):
            self.loop_btn.setChecked(loop)
            self.loop_btn.setProperty("active", "true" if loop else "false")
            self.loop_btn.style().unpolish(self.loop_btn)
            self.loop_btn.style().polish(self.loop_btn)

        with QSignalBlocker(self.in_btn):
            self.in_btn.setChecked(loop_in is not None)
        with QSignalBlocker(self.out_btn):
            self.out_btn.setChecked(loop_out is not None)
        self._refresh_icons()

    def _sync_region_label(
        self,
        *,
        duration: float,
        loop: bool,
        loop_in: float | None,
        loop_out: float | None,
    ) -> None:
        if loop_in is not None or loop_out is not None:
            a = format_replay_time(0.0 if loop_in is None else loop_in)
            b = format_replay_time(duration if loop_out is None else loop_out)
            rtxt = f"{a}-{b}"
            if self.region_label.text() != rtxt or not self.region_label.isVisible():
                self.region_label.setText(rtxt)
                rcol = self._theme.cyan if loop else self._theme.muted
                self.region_label.setStyleSheet(
                    f"color: {rcol}; font-family: {MONO_CSS}; font-size: 11px; padding: 0 4px;"
                )
                self.region_label.show()
        elif self.region_label.isVisible():
            self.region_label.setText("")
            self.region_label.hide()

    def sync(  # noqa: PLR0913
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
        self._set_loading_mode(loading=False)
        if self._empty_mode:
            self._empty_mode = False
            self._set_transport_enabled(enabled=True)
            self.open_btn.setText("Open...")
        sig: tuple[object, ...] = (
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
        self._sync_button_states(
            playing=playing,
            loop=loop,
            loop_in=loop_in,
            loop_out=loop_out,
        )

        idx = self.speed_combo.findData(speed)
        if idx >= 0 and idx != self.speed_combo.currentIndex():
            with QSignalBlocker(self.speed_combo):
                self.speed_combo.setCurrentIndex(idx)

        display_name = f"{filename} \u00b7 {note}" if note else filename
        if self.file_label.text() != display_name:
            self.file_label.setText(display_name)
            self.file_label.setToolTip(display_name)
        self._sync_region_label(
            duration=duration,
            loop=loop,
            loop_in=loop_in,
            loop_out=loop_out,
        )
        self.time_label.setText(f"{format_replay_time(position)} / {format_replay_time(duration)}")
        self.events_btn.setToolTip(
            f"Recorded events ({len(events)})" if events else "Recorded events"
        )
        self.scrubber.set_state(
            duration=duration,
            position=position,
            loop_in=loop_in,
            loop_out=loop_out,
            events=events,
            loop_enabled=loop,
        )
