"""Theme application, adaptive tick loop, and live chrome synchronization."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, QSize, Qt, QTimer
from PySide6.QtWidgets import QApplication, QWidget

from nulz import logfile as dashboard_log
from nulz import settings as dashboard_settings
from nulz.channels import assign_workspace_colors
from nulz.controller import PumpBudget, PumpResult, ViewSnapshot
from nulz.controller_types import pump_continuation_delay_ms
from nulz.qt_ui.grid import WidgetRenderContext
from nulz.qt_ui.icons import render_icon, render_pixmap
from nulz.qt_ui.menubar import sync_menu_states as sync_window_menu_states
from nulz.qt_ui.theme import (
    MONO_CSS,
    apply_theme,
    current_ui_scale,
    scaled_px,
)

if TYPE_CHECKING:
    from nulz.qt_ui.shell import DashboardMainWindow
    from nulz.replay import ReplayProgress

LOG = dashboard_log.logger()


class _ShellRuntimeMixin:
    """Theme scaling, adaptive pump/paint timers, and live status/chrome updates."""

    def apply_theme_name(
        self: DashboardMainWindow,
        name: str,
        *,
        ui_scale: float | None = None,
        force: bool = False,
    ) -> None:
        norm_name = dashboard_settings.normalize_theme(name)
        norm_scale = (
            dashboard_settings.normalize_ui_scale(ui_scale)
            if ui_scale is not None
            else current_ui_scale()
        )
        if not force and self._applied_appearance == (norm_name, norm_scale):
            return
        self._applied_appearance = (norm_name, norm_scale)

        preserve_geom = self.isVisible() and not self.isMaximized() and not self.isFullScreen()
        prev_geom = self.geometry() if preserve_geom else None

        app = QApplication.instance()
        target = app if app is not None else self
        self._theme = apply_theme(target, norm_name, ui_scale=norm_scale)
        self._apply_chrome_scale()
        self.channel_dock.set_theme(self._theme)
        self.dock_host.set_theme(self._theme)
        self.workspace_area.set_theme(self._theme)
        self.replay_bar.set_theme(self._theme)
        self.footer.set_theme(self._theme)
        self.fps_overlay.set_theme(self._theme)
        self._last_src_badge_html = ""
        self._last_widget_paint_sig = None
        self._refresh_top_icons(force=True)
        for listener in tuple(self._theme_listeners):
            listener(self._theme)
        for bar in (*self._all_top_toolbars(), self.tab_bar, self.footer, self.replay_bar):
            bar.style().unpolish(bar)
            bar.style().polish(bar)
            bar.updateGeometry()
            bar.update()
        # Re-apply tab bar button sizes after QSS polish so NewTabBtn keeps its size.
        self.tab_bar.set_theme(self._theme)
        self.toasts.reposition()
        if hasattr(self, "_paint_timer"):
            now = self.controller.clock.monotonic()
            self._sync_chrome(self.controller.snapshot(now), now)
            self._paint_active_widgets()
        if prev_geom is not None:
            if self.geometry() != prev_geom:
                self.setGeometry(prev_geom)
            QTimer.singleShot(
                0,
                lambda g=prev_geom: (
                    self.setGeometry(g)
                    if (
                        not self.closed
                        and self.isVisible()
                        and not self.isMaximized()
                        and not self.isFullScreen()
                        and self.geometry() != g
                    )
                    else None
                ),
            )
        cw = self.centralWidget()
        if cw is not None:
            cw.update()

    def _apply_chrome_scale(self: DashboardMainWindow) -> None:
        """Resize toolbar icon metrics and badge bounds cleanly to match the live UI scale."""
        self.brand_label.setMaximumWidth(scaled_px(180))
        ico_s = scaled_px(14)
        for tb in self._all_top_toolbars():
            tb.setIconSize(QSize(ico_s, ico_s))
        self.channels_btn.setFixedHeight(scaled_px(24))
        self.channels_btn.setIconSize(QSize(scaled_px(14), scaled_px(14)))
        clk_s = scaled_px(13)
        self.clock_icon_label.setFixedSize(clk_s, clk_s)
        for div in self._dividers:
            div.setFixedSize(1, scaled_px(15))

    def _apply_ui_rate(self: DashboardMainWindow, rate_hz: int) -> None:
        self._active_paint_interval_ms = max(16, 1000 // max(1, int(rate_hz)))
        if self._paint_timer.interval() < 200:
            self._paint_timer.setInterval(self._active_paint_interval_ms)

    def _set_btn_prop(self: DashboardMainWindow, widget: QWidget, prop: str, value: str) -> None:
        if widget.property(prop) != value:
            widget.setProperty(prop, value)
            widget.style().unpolish(widget)
            widget.style().polish(widget)

    def _refresh_top_icons(self: DashboardMainWindow, *, force: bool = False) -> None:
        t = self._theme
        connected = self.controller.source_is_active() and self.controller.player is None
        recording = self.controller.recorder is not None
        in_replay = self.controller.player is not None
        replay_open = bool(
            in_replay or self._replay_bar_open or self.controller.replay_loading is not None
        )
        conn_active = connected
        ch_open = self.dock_host.is_dock_visible("channels")
        sig: tuple[object, ...] = (
            t.name,
            connected,
            recording,
            in_replay,
            replay_open,
            conn_active,
            ch_open,
        )
        if not force and sig == self._last_icon_sig:
            return
        self._last_icon_sig = sig

        fs = scaled_px(11)
        ico_s = scaled_px(14)
        self.act_connect.setIcon(
            render_icon(
                "plug" if connected else "plugOff",
                t.green if conn_active else t.soft,
                ico_s,
            )
        )
        self.act_connect.setIconText("Disconnect" if connected else "Connect")

        self.act_record.setIcon(render_icon("rec", t.red if recording else t.soft, ico_s))
        self.act_record.setIconText("Stop Rec" if recording else "Record")

        self.act_mark.setIcon(render_icon("mark", t.soft, ico_s))

        self.act_replay.setIcon(render_icon("replay", t.amber if in_replay else t.soft, ico_s))
        self.act_replay.setIconText("Live" if in_replay else "Replay")
        with QSignalBlocker(self.act_replay):
            self.act_replay.setChecked(replay_open)

        self.act_flasher.setIcon(render_icon("chip", t.soft, ico_s))
        self.act_settings.setIcon(render_icon("gear", t.soft, ico_s))

        ch_icon = render_icon("channels", t.text if ch_open else t.soft, scaled_px(14))
        self.channels_btn.setIcon(ch_icon)
        self.dock_host.set_dock_icon("channels", ch_icon)
        self._set_btn_prop(self.channels_btn, "active", "true" if ch_open else "false")

        self.clock_icon_label.setPixmap(render_pixmap("rec", t.red, scaled_px(10)))
        self.brand_label.setStyleSheet(
            f"color: {t.muted}; font-family: {MONO_CSS}; font-size: {fs}px;"
        )
        clk_fs = scaled_px(10)
        self.trc_badge.setStyleSheet(
            f"color: {t.amber}; font-family: {MONO_CSS}; font-size: {clk_fs}px; font-weight: 700;"
        )
        self.clock_title_label.setStyleSheet(
            f"color: {t.soft}; font-family: {MONO_CSS}; font-size: {clk_fs}px; font-weight: 600;"
        )
        self.clock_label.setStyleSheet(
            f"color: {t.text}; font-family: {MONO_CSS}; font-size: {clk_fs}px; font-weight: 700;"
        )
        for div in self._dividers:
            div.setStyleSheet(f"background-color: {t.line}; border: none;")

    def _start_demo_checked(self: DashboardMainWindow) -> bool:
        if self.controller.start_demo(source_id=self._demo_source):
            return True
        self._demo = False
        self.toasts.push(self.controller.source_detail or "Demo source unavailable")
        return False

    def _start_initial_source(self: DashboardMainWindow) -> None:
        if self.plan.replay is not None:
            self.controller.start_replay(self.plan.replay)
        elif self._demo:
            self._start_demo_checked()
        elif not self.plan.no_auto_connect and self.controller.settings.auto_connect:
            self._start_live_transport()
        if self.plan.record is not None:
            if self.controller.is_primary_protocol_connecting():
                self._pending_record_path = self.plan.record
            else:
                self.controller.start_recording(self.plan.record)

    def _pump_continuation_delay_ms(self: DashboardMainWindow, result: PumpResult) -> int:
        inbox = getattr(self.controller, "inbox", None)
        try_stats = getattr(inbox, "try_stats", None)
        stats = try_stats() if callable(try_stats) else None
        return pump_continuation_delay_ms(
            consecutive_more_work=int(getattr(self, "_consecutive_pump_more_work", 0)),
            consumed_items=(
                int(getattr(result, "consumed_events", 0))
                + int(getattr(result, "consumed_replay_items", 0))
            ),
            replay_seeking=bool(getattr(self.controller, "replay_seeking", False)),
            pending_frames=(None if stats is None else int(getattr(stats, "pending_frames", 0))),
            frame_limit=int(getattr(inbox, "frame_limit", 0) or 0),
        )

    def _schedule_pump_continuation(self: DashboardMainWindow, result: PumpResult) -> None:
        cont_timer = getattr(self, "_pump_continue_timer", None)
        if not result.more_work:
            self._consecutive_pump_more_work = 0
            return
        self._consecutive_pump_more_work = int(getattr(self, "_consecutive_pump_more_work", 0)) + 1
        delay_ms = self._pump_continuation_delay_ms(result)
        if cont_timer is not None:
            cont_timer.start(delay_ms)
        else:
            QTimer.singleShot(delay_ms, self._pump_tick)

    def _pump_tick(self: DashboardMainWindow) -> None:
        if self.closed:
            return
        cont_timer = getattr(self, "_pump_continue_timer", None)
        if cont_timer is not None and cont_timer.isActive():
            cont_timer.stop()
        result = self.controller.pump_step(PumpBudget())
        pending_rec = getattr(self, "_pending_record_path", None)
        if pending_rec is not None and not self.controller.is_primary_protocol_connecting():
            self._pending_record_path = None
            if self.controller.primary_protocol_session() is not None:
                self.controller.start_recording(pending_rec)
        has_error_notice = False
        for notice in result.notices:
            if notice.kind == "source" and notice.severity == "error":
                if notice.retired:
                    continue
                self._show_connection_error_toast(notice.detail, play_cue=False)
                has_error_notice = True
                continue
            self.toasts.push(notice.detail)
            if notice.severity == "error":
                has_error_notice = True
        if has_error_notice:
            self.play_cue("error")
        self._schedule_pump_continuation(result)

    def _adjust_timer_cadence(
        self: DashboardMainWindow,
        *,
        want_fast: bool,
        loading_replay: bool,
    ) -> None:
        app = QApplication.instance()
        bg_window = (
            isinstance(app, QApplication)
            and app.platformName() != "offscreen"
            and app.applicationState() != Qt.ApplicationState.ApplicationActive
        )
        if self.isMinimized() or not self.isVisible():
            target_paint_ms = 250
        elif want_fast:
            target_paint_ms = (
                max(self._active_paint_interval_ms, 100)
                if bg_window
                else self._active_paint_interval_ms
            )
        elif loading_replay:
            target_paint_ms = 50
        else:
            target_paint_ms = 250
        target_pump_ms = 15 if want_fast else (25 if loading_replay else 80)
        paint_timer_type = (
            Qt.TimerType.PreciseTimer
            if (want_fast and not bg_window and target_paint_ms <= 20)
            else Qt.TimerType.CoarseTimer
        )
        pump_timer_type = (
            Qt.TimerType.PreciseTimer if (want_fast and not bg_window) else Qt.TimerType.CoarseTimer
        )
        if self._paint_timer.timerType() != paint_timer_type:
            self._paint_timer.setTimerType(paint_timer_type)
        if self._paint_timer.interval() != target_paint_ms:
            self._paint_timer.setInterval(target_paint_ms)
        for timer in (self._pump_timer, getattr(self, "_pump_continue_timer", None)):
            if timer is not None and timer.timerType() != pump_timer_type:
                timer.setTimerType(pump_timer_type)
        if self._pump_timer.interval() != target_pump_ms:
            self._pump_timer.setInterval(target_pump_ms)

    def _build_widget_paint_sig(
        self: DashboardMainWindow, view: ViewSnapshot
    ) -> tuple[object, ...]:
        player = self.controller.player
        rom_session = self.rom_plugin.session if self.rom_plugin is not None else None
        cmp_session = (
            getattr(rom_session, "compare_session", None) if rom_session is not None else None
        )
        compare_bytes_id = (
            id(rom_session.compare_bytes)
            if (rom_session is not None and rom_session.compare_bytes is not None)
            else 0
        )
        ev_sig = self.controller.events_signature()
        run_states = tuple((r.name, r.state) for r in self.controller.model.drive.acceleration.runs)
        rom_tracker = getattr(self.rom_plugin, "tracker", None)
        return (
            view.completed_groups,
            bool(view.source_active),
            getattr(self.controller.model, "last_snapshot_monotonic", None),
            view.runs,
            run_states,
            ev_sig,
            self.controller.data_epoch,
            getattr(self.controller.history, "version", 0),
            self.controller.watch_manager.revision
            if hasattr(self.controller, "watch_manager")
            else 0,
            player.position if player is not None else None,
            player.region() if player is not None else None,
            bool(player.loop) if player is not None else False,
            bool(player.playing) if player is not None else False,
            self._workspace.active_tab_id,
            self._theme.name,
            round(current_ui_scale(), 2),
            self.controller.settings.unit_system,
            tuple(sorted(self.controller.settings.channel_units.items())),
            id(self.controller.catalog),
            id(self._workspace),
            id(rom_session) if rom_session is not None else 0,
            rom_session.revision if rom_session is not None else -1,
            rom_tracker.revision if rom_tracker is not None else -1,
            id(cmp_session) if cmp_session is not None else 0,
            cmp_session.revision if cmp_session is not None else -1,
            compare_bytes_id,
            getattr(self.rom_plugin, "_compare_view", ""),
        )

    def _paint_tick(self: DashboardMainWindow) -> None:
        if self.closed:
            return
        t0 = time.perf_counter()
        now = self.controller.clock.monotonic()
        view = self.controller.snapshot(now)
        self._sync_chrome(view, now)

        player = self.controller.player
        in_replay = player is not None
        loading_replay = self.controller.replay_loading is not None
        replay_playing = bool(player is not None and player.playing)
        want_fast = (view.source_active and not in_replay and not loading_replay) or replay_playing
        self._adjust_timer_cadence(want_fast=want_fast, loading_replay=loading_replay)

        if self.isMinimized():
            return

        paint_sig = self._build_widget_paint_sig(view)
        if paint_sig != self._last_widget_paint_sig:
            self._last_widget_paint_sig = paint_sig
            self._paint_active_widgets()
        elif self.workspace_area.canvas.has_due_card_refresh(now):
            self._paint_due_widgets(now)
        work_ms = (time.perf_counter() - t0) * 1000.0
        if self.fps_overlay.isVisible():
            self.fps_overlay.record_frame(work_ms, now, idle=not want_fast)

    def update_ecu_identity_label(self: DashboardMainWindow) -> None:
        """Display the active engine/MCU identity beside ROM when known; hide when unknown."""
        session = self.rom_plugin.session if self.rom_plugin is not None else None
        sig = (id(session) if session is not None else 0,)
        if sig == self._last_ecu_identity_sig:
            return
        self._last_ecu_identity_sig = sig

        label = ""
        tip = ""
        if session is not None:
            rid = session.definition.rom_id
            engine = (rid.submodel or rid.model or rid.xmlid).strip()
            mcu = (rid.memmodel or "").strip()
            label = f"{engine} / {mcu}" if (engine and mcu) else (engine or mcu)
            parts = [p for p in (rid.make, rid.model, rid.submodel, rid.memmodel, rid.xmlid) if p]
            tip = " \u00b7 ".join(parts)
        if label:
            if self.brand_label.text() != label:
                self.brand_label.setText(label)
                self.brand_label.setToolTip(tip)
        elif self.brand_label.text():
            self.brand_label.setText("")
            self.brand_label.setToolTip("")

    def _sync_topbar_button_states(
        self: DashboardMainWindow,
        *,
        in_replay: bool | None = None,
        loading_replay: ReplayProgress | None = None,
        recording: bool | None = None,
        connected: bool | None = None,
    ) -> None:
        eff_in_replay = (
            (self.controller.player is not None) if in_replay is None else bool(in_replay)
        )
        eff_loading = self.controller.replay_loading if loading_replay is None else loading_replay
        eff_recording = (
            (self.controller.recorder is not None) if recording is None else bool(recording)
        )
        eff_connected = (
            bool(self.controller.source_is_active() and not eff_in_replay and eff_loading is None)
            if connected is None
            else bool(connected)
        )
        bus_busy = bool(self.bus_exclusive_active)
        self.act_connect.setEnabled(not eff_in_replay and not bus_busy)
        self.act_record.setEnabled(
            not eff_in_replay and not bus_busy and (eff_recording or eff_connected)
        )
        self.act_mark.setEnabled(eff_recording and not eff_in_replay and not bus_busy)
        self.act_replay.setEnabled(not bus_busy)
        self.act_flasher.setEnabled(not bus_busy)
        self.act_settings.setEnabled(not bus_busy)

    def play_audio_cue(self: DashboardMainWindow, cue_id: str) -> None:
        """Play a workbench audio cue if the window is still open and audio cues are enabled."""
        norm = str(cue_id or "").strip()
        if not norm or self.closed:
            return
        self.audio.play(norm)

    def _sync_audio_cues(self: DashboardMainWindow, *, connected: bool) -> None:
        if self._last_audio_connected is not None and connected != self._last_audio_connected:
            self.audio.play("connect" if connected else "disconnect")
        self._last_audio_connected = connected

    def _resolve_source_badge_spec(
        self: DashboardMainWindow,
        *,
        connected: bool,
        in_replay: bool,
        loading_replay: ReplayProgress | None,
    ) -> tuple[str, str, str, str]:
        t = self._theme
        tip = ""
        if loading_replay is not None:
            spec = ("LOADING", t.amber, t.amber)
        elif in_replay:
            spec = ("REPLAY", t.amber, t.amber)
        elif self._demo and connected:
            spec = ("DEMO", t.green, t.text)
        elif not connected:
            spec = ("DISCONNECTED", t.red, t.text)
        elif (
            hasattr(self.controller, "connection_mode")
            and self.controller.connection_mode() == "protocol"
        ):
            meta = self.controller.primary_protocol_meta()
            tgt_name = (
                meta.display_name
                if meta is not None and meta.display_name
                else getattr(self.controller, "_primary_protocol_target_name", "")
            )
            lbl, dot = (
                ("CONNECTING", t.amber)
                if self.controller.source_state == "connecting"
                else ("POLLING", t.green)
            )
            spec = (lbl, dot, t.text)
            tip = f"Protocol Polling (Active TX): {tgt_name}" if tgt_name else "Protocol Polling"
        elif self._ack:
            spec = ("CONNECTED", t.green, t.text)
        elif bool(getattr(self, "hardware_listen_only_supported", True)):
            spec = ("LISTEN-ONLY", t.amber, t.text)
        else:
            spec = ("TX DISABLED", t.amber, t.text)
            tip = (
                "Software TX block only: this adapter/interface may still ACK CAN frames on "
                "the bus."
            )
        return (*spec, tip)

    def _sync_source_badge(
        self: DashboardMainWindow,
        *,
        connected: bool,
        in_replay: bool,
        loading_replay: ReplayProgress | None,
    ) -> None:
        src_label, dot_color, text_color, badge_tip = self._resolve_source_badge_spec(
            connected=connected,
            in_replay=in_replay,
            loading_replay=loading_replay,
        )

        badge_fs = scaled_px(11)
        src_html = (
            f'<span style="color:{dot_color};font-size:{badge_fs}px;">\u25cf</span> '
            f'<span style="color:{text_color};font-family:{MONO_CSS};'
            f'font-size:{badge_fs}px;font-weight:600;">{src_label}</span>'
        )
        if src_html != self._last_src_badge_html:
            self._last_src_badge_html = src_html
            self.source_badge.setText(src_html)
        connected_ok = connected and self.controller.source_state == "connected"
        if connected_ok and not getattr(self, "_last_source_connected_ok", False):
            self._dismiss_connection_error_toast()
        self._last_source_connected_ok = connected_ok
        tip = (
            self.controller.source_detail
            if (not connected and self.controller.source_state == "error")
            else (
                self.controller.active_demo_source_name if (self._demo and connected) else badge_tip
            )
        )
        if self.source_badge.toolTip() != tip:
            self.source_badge.setToolTip(tip)

    def _sync_replay_bar(
        self: DashboardMainWindow,
        *,
        loading_replay: ReplayProgress | None,
        now: float,
    ) -> None:
        player = self.controller.player
        if loading_replay is not None:
            self.replay_bar.show()
            self.replay_bar.sync_loading(loading_replay, now)
        elif player is not None:
            self._replay_bar_open = True
            self.replay_bar.show()
            self.replay_bar.sync(
                filename=player.timeline.path.name,
                position=player.position,
                duration=player.duration,
                playing=player.playing,
                loop=player.loop,
                loop_in=player.loop_in,
                loop_out=player.loop_out,
                speed=player.speed,
                events=self.controller.events(),
                note=self.controller.replay_note,
            )
        elif self._replay_bar_open:
            self.replay_bar.show()
            self.replay_bar.sync_empty()
        else:
            self.replay_bar.hide()

    def _sync_record_clock(
        self: DashboardMainWindow,
        *,
        recording: bool,
        in_replay: bool,
        now: float,
    ) -> None:
        if recording and not in_replay:
            if self._record_started_mono is None:
                self._record_started_mono = now
            sec = max(0, int(now - self._record_started_mono))
            clock_pair = ("REC", f"{sec // 60:02d}:{sec % 60:02d}")
            if not self._clock_group.isVisible():
                self._clock_group.show()
            if clock_pair != self._last_clock_text:
                self._last_clock_text = clock_pair
                self.clock_title_label.setText(clock_pair[0])
                self.clock_label.setText(clock_pair[1])
        else:
            self._record_started_mono = None
            if self._clock_group.isVisible():
                self._clock_group.hide()
            self._last_clock_text = ("", "")

    def _on_dynamic_watch_changed(self: DashboardMainWindow) -> None:
        self._sync_workspace_ui()
        self._sync_menu_states(force=True)
        self._paint_tick()

    def _sync_watch_chrome(
        self: DashboardMainWindow,
        *,
        in_replay: bool,
    ) -> tuple[str, str] | None:
        wm = getattr(self.controller, "watch_manager", None)
        pill = getattr(self, "watch_pill_btn", None)
        if wm is None:
            if pill is not None:
                self.set_topbar_widget_visible(pill, False)  # noqa: FBT003
            return None
        snap = wm.snapshot()
        show_pill = bool(snap.active and not in_replay)
        if pill is not None:
            if show_pill:
                txt = f"Watch: {snap.signal_count} ch"
                if pill.text() != txt:
                    pill.setText(txt)
                t = self._theme
                icon_color = t.cyan if snap.confirmed else t.amber
                icon_sig = (t.name, icon_color)
                if getattr(self, "_last_watch_pill_icon_sig", None) != icon_sig:
                    self._last_watch_pill_icon_sig = icon_sig
                    pill.setIcon(render_icon("crosshair", icon_color, scaled_px(14)))
                st = snap.status
                hz_part = f" · {st.effective_hz:.1f} Hz" if st.effective_hz is not None else ""
                conf_txt = "confirmed" if snap.confirmed else "pending"
                tip = (
                    f"Dynamic Watch: {snap.provider_name}\n"
                    f"{snap.signal_count} channel(s) · {st.group_count} group(s){hz_part} "
                    f"({conf_txt})"
                )
                if pill.toolTip() != tip:
                    pill.setToolTip(tip)
                pill.setEnabled(not self.bus_exclusive_active)
            self.set_topbar_widget_visible(pill, show_pill)
        if not show_pill:
            return None
        t = self._theme
        seg_color = t.cyan if snap.confirmed else t.amber
        seg_html = f'<span style="color:{seg_color};">Watch {snap.signal_count} ch</span>'
        seg_tip = (
            f"Watch:      {snap.signal_count} ch ({snap.provider_name}, "
            f"{'confirmed' if snap.confirmed else 'pending'})"
        )
        return (seg_html, seg_tip)

    def _collect_footer_segments(
        self: DashboardMainWindow,
        view: ViewSnapshot,
        *,
        in_replay: bool,
    ) -> list[tuple[str, str]]:
        plugin_segments: list[tuple[str, str]] = []
        watch_seg = self._sync_watch_chrome(in_replay=in_replay)
        if watch_seg is not None:
            plugin_segments.append(watch_seg)
        for contributor in tuple(self._status_bar_contributors):
            try:
                segs = contributor(view, self._theme)
                if segs:
                    plugin_segments.extend(segs)
            except Exception:
                LOG.debug("status bar contributor raised", exc_info=True)
        return plugin_segments

    def _sync_chrome(self: DashboardMainWindow, view: ViewSnapshot, now: float) -> None:
        t = self._theme
        in_replay = self.controller.player is not None
        loading_replay = self.controller.replay_loading
        recording = self.controller.recorder is not None
        connected = view.source_active and not in_replay and loading_replay is None

        self._sync_topbar_button_states(
            in_replay=in_replay,
            loading_replay=loading_replay,
            recording=recording,
            connected=connected,
        )
        self.update_ecu_identity_label()
        self._sync_audio_cues(connected=connected)
        self._sync_source_badge(
            connected=connected,
            in_replay=in_replay,
            loading_replay=loading_replay,
        )

        for listener in tuple(self._chrome_sync_listeners):
            listener(view, t)

        mismatch = view.status.label == "SCHEMA MISMATCH"
        self.schema_warn_badge.setVisible(mismatch)
        if mismatch:
            self.schema_warn_badge.setText(
                f'<span style="color:{t.red};font-family:{MONO_CSS};'
                f'font-size:11px;font-weight:700;">SCHEMA MISMATCH</span>'
            )

        show_trc = recording and getattr(self.controller, "_live_trc_path", None) is not None
        self.trc_badge.setVisible(show_trc)
        self._sync_replay_bar(loading_replay=loading_replay, now=now)
        self._sync_record_clock(recording=recording, in_replay=in_replay, now=now)

        if self.dock_host.is_dock_visible("channels") and (
            now - self._last_dock_refresh_mono >= 0.25
        ):
            self._last_dock_refresh_mono = now
            self.channel_dock.refresh_values(self.controller)
        conn_mode = self.controller.connection_mode()
        protocol_mode = conn_mode == "protocol"
        proto_meta = self.controller.primary_protocol_meta() if protocol_mode else None
        is_kline = self._transport_provider == "serial-kline" or (
            proto_meta is not None and proto_meta.transport_hint.strip().lower() == "kline"
        )
        ch_disp = self._format_channel_display()
        if in_replay:
            source_short = "Trace"
        elif self._demo:
            source_short = self.controller.active_demo_source_name or "Demo"
        elif protocol_mode:
            tgt_lbl = (
                proto_meta.display_name
                if proto_meta is not None and proto_meta.display_name
                else getattr(self.controller, "_primary_protocol_target_name", "") or "Protocol"
            )
            source_short = f"{tgt_lbl} \u00b7 {ch_disp}" if ch_disp else tgt_lbl
        else:
            source_short = ch_disp
        plugin_segments = self._collect_footer_segments(view, in_replay=in_replay)
        self.footer.update_from_snapshot(
            view,
            record_status=self.controller.record_status,
            raw_record_status=self.controller.raw_record_status,
            control_status=self.controller.control_status,
            source_short=source_short,
            bitrate=self._bitrate,
            in_replay=in_replay,
            demo=self._demo,
            protocol_mode=protocol_mode,
            is_kline=is_kline,
            plugin_segments=plugin_segments,
            now_mono=now,
        )
        self._refresh_top_icons()
        self._sync_menu_states(now_mono=now)

    def _sync_menu_states(
        self: DashboardMainWindow,
        *,
        force: bool = False,
        now_mono: float | None = None,
    ) -> None:
        sync_window_menu_states(self, force=force, now_mono=now_mono)

    def _effective_colors(self: DashboardMainWindow) -> dict[str, str]:
        cat = self.controller.catalog
        key: tuple[object, ...] = (id(self._workspace), id(cat))
        if key != self._cached_colors_key:
            self._cached_colors = (
                assign_workspace_colors(
                    self._workspace.tabs,
                    cat,
                    color_mode=self._workspace.color_mode,
                    overrides=self._workspace.colors,
                ).effective
                if cat is not None
                else {}
            )
            self._cached_colors_key = key
        return self._cached_colors

    def _schedule_scroll_refresh(self: DashboardMainWindow) -> None:
        if self.closed or self._scroll_refresh_timer.isActive():
            return
        elapsed_ms = (self.controller.clock.monotonic() - self._last_scroll_refresh_mono) * 1000.0
        delay_ms = 0 if elapsed_ms >= 16.0 else max(1, int(16.0 - elapsed_ms))
        self._scroll_refresh_timer.start(delay_ms)

    def _flush_scroll_refresh(self: DashboardMainWindow) -> None:
        if self.closed or self.isMinimized():
            return
        self._last_scroll_refresh_mono = self.controller.clock.monotonic()
        self._last_widget_paint_sig = None
        self._paint_active_widgets()

    def _make_render_context(self: DashboardMainWindow) -> WidgetRenderContext:
        return WidgetRenderContext(
            controller=self.controller,
            catalog=self.controller.catalog,
            theme=self._theme,
            colors=self._effective_colors(),
            replay_active=self.controller.player is not None,
        )

    def _paint_active_widgets(self: DashboardMainWindow) -> None:
        self.workspace_area.canvas.refresh_all(self._make_render_context())

    def _paint_due_widgets(self: DashboardMainWindow, now_mono: float) -> None:
        self.workspace_area.canvas.refresh_due(self._make_render_context(), now_mono)

    def _sync_workspace_ui(self: DashboardMainWindow) -> None:
        self._cached_colors_key = None
        self._last_widget_paint_sig = None
        self.workspace_area.sync_workspace(self._workspace)
        cat = self.controller.catalog
        cat_sig: tuple[object, ...] = (
            id(cat) if cat is not None else 0,
            self.controller.settings.unit_system,
            tuple(sorted(self.controller.settings.channel_units.items())),
        )
        if cat_sig != self._last_dock_catalog_sig:
            self._last_dock_catalog_sig = cat_sig
            self.channel_dock.set_catalog(cat)
