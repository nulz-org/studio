"""Theme application, chrome scaling, and top-bar icon styling for the shell window."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, QSize, QTimer
from PySide6.QtWidgets import QApplication, QWidget

from nulz import settings as dashboard_settings
from nulz.qt_ui.icons import render_icon, render_pixmap
from nulz.qt_ui.theme import (
    MONO_CSS,
    apply_theme,
    current_ui_scale,
    scaled_px,
)

if TYPE_CHECKING:
    from nulz.qt_ui.shell import DashboardMainWindow


class _ShellThemeMixin:
    """Theme scaling, QSS re-polish, and top-bar icon synchronization."""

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
            view = self.controller.snapshot(now)
            self._sync_chrome(view, now)
            self._paint_active_widgets_now(view=view)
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
