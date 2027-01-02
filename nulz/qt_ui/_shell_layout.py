"""Main window UI scaffolding, dock layout persistence, menubar wiring, and shortcuts."""

from __future__ import annotations

import base64
import contextlib
from typing import TYPE_CHECKING

from PySide6.QtCore import QByteArray, QEvent, QObject, QSize, Qt, QTimer
from PySide6.QtGui import QAction, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QPushButton,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from nulz.qt_ui.card_base import QUICK_CLOSE_WIDGET_TYPES, WidgetCardBase
from nulz.qt_ui.chrome import FpsOverlay, ProtocolFooter, ToastStack
from nulz.qt_ui.docks import ChannelCatalogDock, DockHost
from nulz.qt_ui.grid import WorkspaceArea, WorkspaceTabBar
from nulz.qt_ui.menubar import (
    build_menubar as build_window_menubar,
)
from nulz.qt_ui.menubar import (
    mount_menu_contribution as mount_window_menu_contribution,
)
from nulz.qt_ui.replay_bar import ReplayTransportBar
from nulz.qt_ui.ui_ids import set_ui_id, set_ui_ids

if TYPE_CHECKING:
    from collections.abc import Callable

    from nulz.extensions import MenuContribution
    from nulz.qt_ui.shell import DashboardMainWindow


class _ShellLayoutMixin:
    """UI construction, dock layout save/restore, menubar wiring, and window shortcuts."""

    def _set_channel_display_label(
        self: DashboardMainWindow, provider_id: str, channel: str, label: str
    ) -> None:
        pid = (provider_id or "").strip().lower()
        ch = (channel or "").strip()
        lbl = (label or "").strip()
        if pid and ch and lbl:
            self._channel_display_labels[(pid, ch)] = lbl

    def _cached_channel_display_label(self: DashboardMainWindow) -> str:
        ch = (self._channel or "").strip()
        if not ch:
            return ""
        pid = (self._transport_provider or "").strip().lower()
        if pid in {"j2534", "sm2", "gs_usb"}:
            return self._channel_display_labels.get((pid, ch)) or ""
        return ""

    def _format_channel_display(self: DashboardMainWindow) -> str:
        ch = (self._channel or "").strip()
        pid = (self._transport_provider or "").strip().lower()
        if not ch or pid not in {"j2534", "sm2", "gs_usb"}:
            return ch
        cached = self._cached_channel_display_label()
        if cached:
            return cached
        if pid == "sm2":
            from nulz.transport.sm2_defs import format_sm2_channel_label  # noqa: PLC0415

            return format_sm2_channel_label(ch)
        if pid == "gs_usb":
            if self._demo or self.plan.smoke_test:
                return ch
            from nulz.transport.gs_usb import resolve_gs_usb_channel_display_name  # noqa: PLC0415

            resolved = resolve_gs_usb_channel_display_name(ch)
            self._channel_display_labels[(pid, ch)] = resolved
            return resolved
        return ch.replace("\\", "/").rsplit("/", 1)[-1] if ch.lower().endswith(".dll") else ch

    def _make_vdivider(self: DashboardMainWindow) -> QFrame:
        div = QFrame(self)
        div.setFrameShape(QFrame.Shape.VLine)
        div.setFixedSize(1, 15)
        self._dividers.append(div)
        return div

    def _init_shared_actions(self: DashboardMainWindow) -> None:
        """Create window-owned QActions shared between QMenuBar and the main QToolBar."""

        def _mk(
            text: str,
            icon_text: str,
            tooltip: str,
            slot: Callable[[], object],
            *,
            shortcut: str | None = None,
        ) -> QAction:
            act = QAction(text, self)
            act.setIconText(icon_text)
            act.setToolTip(tooltip)
            if shortcut is not None and shortcut != "":
                act.setShortcut(QKeySequence(shortcut))
            act.triggered.connect(lambda _checked=False: slot())
            return act

        self.act_connect = _mk(
            "Connect",
            "Connect",
            "Connect / Disconnect (F5)",
            self.toggle_connect,
            shortcut="F5",
        )
        self.act_record = _mk(
            "Start Recording",
            "Record",
            "Start / Stop Recording (F9)",
            self.toggle_record,
            shortcut="F9",
        )
        self.act_mark = _mk(
            "Set Manual Marker (M)",
            "Mark",
            "Set Manual Marker (M)",
            self.mark_now,
        )
        self.act_replay = _mk(
            "Toggle Replay Bar",
            "Replay",
            "Show / Hide Replay Bar (Alt+Shift+R)",
            self.toggle_replay_mode,
            shortcut="Alt+Shift+R",
        )
        self.act_replay.setCheckable(True)
        self.act_flasher = _mk(
            "ECU Flasher...",
            "Flasher",
            "ECU Flasher (Read / Write)...",
            self.open_flash_dialog,
        )
        self.act_settings = _mk(
            "Settings...",
            "Settings",
            "Settings (Ctrl+,)",
            self.open_settings_dialog,
        )

    def _build_top_toolbars(self: DashboardMainWindow) -> None:
        self.top_bar = QToolBar("Main Toolbar", self)
        self.top_bar.setObjectName("MainToolBar")
        self.top_bar.setMovable(True)
        self.top_bar.setFloatable(True)
        self.top_bar.setIconSize(QSize(14, 14))
        self.top_bar.setContentsMargins(0, 0, 0, 0)
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, self.top_bar)

        self.connect_btn = self.add_toolbar_action_button(self.top_bar, self.act_connect)
        self.rec_btn = self.add_toolbar_action_button(self.top_bar, self.act_record)
        self.mark_btn = self.add_toolbar_action_button(self.top_bar, self.act_mark)
        self.replay_btn = self.add_toolbar_action_button(self.top_bar, self.act_replay)
        self.top_bar.addSeparator()
        self.flasher_btn = self.add_toolbar_action_button(self.top_bar, self.act_flasher)
        self.settings_btn = self.add_toolbar_action_button(self.top_bar, self.act_settings)

        # Off-toolbar labels kept updated for status queries; live state lives in QStatusBar.
        self.source_badge = self._make_hidden_rich_label("\u25cf DISCONNECTED")
        self.schema_warn_badge = self._make_hidden_rich_label("SCHEMA MISMATCH")

        # Recording timer & TRC badge mounted in ProtocolFooter while recording is active.
        self._clock_group = QWidget(self)
        clock_lay = QHBoxLayout(self._clock_group)
        clock_lay.setContentsMargins(4, 0, 4, 0)
        clock_lay.setSpacing(4)
        self.clock_icon_label = QLabel(self._clock_group)
        self.clock_icon_label.setFixedSize(10, 10)
        clock_lay.addWidget(self.clock_icon_label)
        self.clock_title_label = QLabel("REC", self._clock_group)
        clock_lay.addWidget(self.clock_title_label)
        self.clock_label = QLabel("00:00", self._clock_group)
        clock_lay.addWidget(self.clock_label)
        self.trc_badge = QLabel("TRC", self._clock_group)
        self.trc_badge.hide()
        clock_lay.addWidget(self.trc_badge)
        self._clock_group.hide()

        # Secondary movable toolbar on the same top row for extension status controls.
        self.ext_bar = QToolBar("Extensions", self)
        self.ext_bar.setObjectName("ExtensionsToolBar")
        self.ext_bar.setProperty("plugin_toolbar", "true")
        self.ext_bar.setMovable(True)
        self.ext_bar.setFloatable(True)
        self.ext_bar.setIconSize(QSize(14, 14))
        self.ext_bar.setContentsMargins(0, 0, 0, 0)
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, self.ext_bar)

        self.brand_label = QLabel("", self)
        self.brand_label.hide()
        self._topbar_ext_anchor_action: QAction | None = None
        self.ext_bar.hide()
        self._init_watch_pill()

        self._apply_toolbar_button_style(self.controller.settings.toolbar_button_style)
        set_ui_ids(
            (
                (self.top_bar, "shell.toolbar.main"),
                (self.ext_bar, "shell.toolbar.ext"),
                (self.watch_pill_btn, "shell.pill.watch"),
                (self.connect_btn, "shell.btn.connect"),
                (self.rec_btn, "shell.btn.record"),
                (self.mark_btn, "shell.btn.mark"),
                (self.replay_btn, "shell.btn.replay"),
                (self.flasher_btn, "shell.btn.flasher"),
                (self.settings_btn, "shell.btn.settings"),
                (self.source_badge, "shell.badge.source"),
                (self.schema_warn_badge, "shell.badge.schema_warn"),
                (self.brand_label, "shell.badge.brand"),
                (self.trc_badge, "shell.badge.trc"),
                (self._clock_group, "shell.clock.group"),
                (self.clock_label, "shell.clock.value"),
            )
        )

    def _make_hidden_rich_label(self: DashboardMainWindow, text: str) -> QLabel:
        lbl = QLabel(text, self)
        lbl.setTextFormat(Qt.TextFormat.RichText)
        lbl.hide()
        return lbl

    def _init_watch_pill(self: DashboardMainWindow) -> None:
        self.watch_pill_btn = QToolButton(self)
        self.watch_pill_btn.setObjectName("WatchPillBtn")
        self.watch_pill_btn.setAutoRaise(False)
        self.watch_pill_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.watch_pill_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.watch_pill_btn.setIconSize(QSize(14, 14))
        self.watch_pill_btn.setText("Watch: 0 ch")
        self.watch_pill_btn.setToolTip("Dynamic Watch status (click to configure)")
        self.watch_pill_btn.clicked.connect(self.open_dynamic_watch_dialog)
        self.add_topbar_extension_widget(self.watch_pill_btn)
        self.set_topbar_widget_visible(self.watch_pill_btn, False)  # noqa: FBT003

    def _build_replay_bar(self: DashboardMainWindow) -> None:
        self.replay_bar = ReplayTransportBar(self)
        self.addToolBar(Qt.ToolBarArea.BottomToolBarArea, self.replay_bar)
        self.replay_bar.hide()
        self.replay_bar.play_toggled.connect(self.controller.toggle_play)
        self.replay_bar.loop_toggled.connect(self.controller.toggle_loop)
        self.replay_bar.mark_in_clicked.connect(self.controller.toggle_loop_in)
        self.replay_bar.mark_out_clicked.connect(self.controller.toggle_loop_out)
        self.replay_bar.speed_changed.connect(self._on_replay_speed_changed)
        self.replay_bar.seek_requested.connect(self._on_replay_seek)
        self.replay_bar.events_clicked.connect(self.open_events_dialog)
        self.replay_bar.export_clicked.connect(self.open_export_loop_dialog)
        self.replay_bar.open_file_clicked.connect(self.open_replay_file_dialog)
        self.replay_bar.cancel_load_clicked.connect(self.controller.cancel_replay_load)

    def _build_central_workspace(self: DashboardMainWindow) -> QWidget:
        workspace_host = QWidget(self)
        ws_layout = QVBoxLayout(workspace_host)
        ws_layout.setContentsMargins(0, 0, 0, 0)
        ws_layout.setSpacing(0)

        self.tab_bar = WorkspaceTabBar(workspace_host)
        self.channels_btn = QPushButton("Channels", self.tab_bar)
        self.channels_btn.setObjectName("DockToolBtn")
        self.channels_btn.setIconSize(QSize(14, 14))
        self.channels_btn.setFixedHeight(24)
        self.channels_btn.setToolTip("Toggle Channel Catalog (Ctrl+K)")
        self.channels_btn.clicked.connect(self.toggle_channel_catalog)
        self.channels_btn.hide()
        set_ui_id(self.channels_btn, "shell.btn.channels")
        ws_layout.addWidget(self.tab_bar)

        self.workspace_area = WorkspaceArea(
            self.factory_registry, workspace_host, tab_bar=self.tab_bar
        )
        ws_layout.addWidget(self.workspace_area, 1)
        self.workspace_area.load_preset_requested.connect(self.open_presets_dialog)
        self.workspace_area.new_tab_requested.connect(self.new_tab)
        self.workspace_area.add_widget_requested.connect(lambda: self.open_widget_editor(None))
        self.tab_bar.tab_selected.connect(self.select_tab)
        self.tab_bar.tab_reordered.connect(self.reorder_tab)
        self.tab_bar.rename_tab_requested.connect(self.rename_tab)
        self.tab_bar.duplicate_tab_requested.connect(self.duplicate_tab)
        self.tab_bar.delete_tab_requested.connect(lambda tid: self.delete_tab(tid, confirm=True))
        self.tab_bar.add_widget_requested.connect(lambda: self.open_widget_editor(None))

        self._wire_canvas_signals()
        return workspace_host

    def _wire_canvas_signals(self: DashboardMainWindow) -> None:
        canvas = self.workspace_area.canvas
        canvas.layout_committed.connect(self._on_grid_layout_committed)
        canvas.widgets_swapped.connect(lambda a, b: self.toasts.push(f'Swapped "{a}" and "{b}"'))
        canvas.edit_widget_requested.connect(self.open_widget_editor)
        canvas.duplicate_widget_requested.connect(self.duplicate_widget)
        canvas.remove_widget_requested.connect(lambda wid: self.remove_widget(wid, confirm=True))
        canvas.quick_close_widget_requested.connect(
            lambda wid: self.remove_widget(wid, confirm=False)
        )
        canvas.collapse_widget_requested.connect(self.toggle_widget_collapsed)
        canvas.channel_dropped_on_canvas.connect(self._on_channel_dropped_on_canvas)
        canvas.channel_dropped_on_widget.connect(self._on_channel_dropped_on_widget)
        canvas.widget_options_updated.connect(self._on_widget_options_updated)
        canvas.widget_type_change_requested.connect(self._on_widget_type_change_requested)
        canvas.color_pick_requested.connect(self.open_channel_color_picker)
        canvas.plot_seek_requested.connect(self._on_replay_seek)
        canvas.add_widget_requested.connect(lambda: self.open_widget_editor(None))
        canvas.viewport_scrolled.connect(self._schedule_scroll_refresh)
        self._scroll_refresh_timer = QTimer(self)
        self._scroll_refresh_timer.setSingleShot(True)
        self._scroll_refresh_timer.timeout.connect(self._flush_scroll_refresh)
        self._last_scroll_refresh_mono: float = 0.0

    def _build_ui(self: DashboardMainWindow) -> None:
        self._dividers: list[QFrame] = []
        self._topbar_widget_actions: dict[QWidget, QAction] = {}
        self._topbar_widget_owners: dict[QWidget, QToolBar] = {}
        self._plugin_toolbars: dict[str, QToolBar] = {}
        self._replay_bar_open: bool = False
        self._init_shared_actions()
        self._build_top_toolbars()
        self._build_replay_bar()

        central = QWidget(self)
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        workspace_host = self._build_central_workspace()

        self.dock_host = DockHost(
            workspace_host,
            registry=self.dock_registry,
            initial_widths=self.controller.settings.dock_widths,
            hover_open=bool(self.controller.settings.dock_hover_open),
            parent=self,
        )
        self.dock_host.dock_width_changed.connect(self._on_dock_width_changed)
        self.dock_host.dock_visibility_changed.connect(self._on_dock_visibility_changed)

        self.channel_dock = ChannelCatalogDock(self)
        self.channel_dock.channel_add_requested.connect(self.add_channel_widget)
        self.channel_dock.virtuals_requested.connect(self.open_virtuals_dialog)
        self.channel_dock.poll_params_requested.connect(self.open_protocol_parameters_dialog)
        self.channel_dock.dynamic_watch_requested.connect(self.open_dynamic_watch_dialog)
        self.channel_dock.close_requested.connect(self._hide_channel_catalog)
        self.dock_host.register_dock_widget("channels", self.channel_dock, visible=False)
        main_layout.addWidget(self.dock_host, 1)

        self.footer = ProtocolFooter(self)
        self.footer.info_requested.connect(self.open_protocol_info_dialog)
        self.footer.adapter_settings_requested.connect(
            lambda: self.open_settings_dialog(section="connection")
        )
        self.footer.add_recording_widget(self._clock_group)
        self.setStatusBar(self.footer)

        self.toasts = ToastStack(self)

        self.fps_overlay = FpsOverlay(self.footer, inline=True)
        self.footer.add_fps_widget(self.fps_overlay)
        self.fps_overlay.setVisible(bool(self.controller.settings.show_fps_overlay))
        self.workspace_area.installEventFilter(self)
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.save_window_layout)

    def _icon_button(
        self: DashboardMainWindow, tooltip: str, slot: Callable[[], object]
    ) -> QToolButton:
        btn = QToolButton(self)
        btn.setObjectName("IconBarBtn")
        btn.setFixedSize(24, 24)
        btn.setIconSize(QSize(14, 14))
        btn.setToolTip(tooltip)
        btn.clicked.connect(slot)
        return btn

    def _on_dock_visibility_changed(
        self: DashboardMainWindow,
        dock_id: str,
        visible: bool,  # noqa: FBT001
    ) -> None:
        if not self.closed:
            self._refresh_top_icons()
            self._sync_menu_states(force=True)
            if dock_id == "channels" and visible and hasattr(self, "channel_dock"):
                self.channel_dock.refresh_values(self.controller)
                self._last_dock_refresh_mono = self.controller.clock.monotonic()

    def toggle_dock_hover_open(self: DashboardMainWindow) -> None:
        """Toggle Visual Studio style Auto-Hide open-on-hover and persist it."""
        new_val = not bool(self.controller.settings.dock_hover_open)
        self.dock_host.set_hover_open(new_val)
        self.controller.store_settings(dock_hover_open=new_val)
        self._sync_menu_states(force=True)

    def reset_dock_layout(self: DashboardMainWindow) -> None:
        """Reset side panels, toolbars, and window state to their default positions."""
        self.dock_host.reset_layout()
        self.controller.store_settings(
            dock_layout_state="",
            window_state="",
            window_geometry="",
        )
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, self.top_bar)
        self.top_bar.show()
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, self.ext_bar)
        self._sync_ext_toolbar_visibility()
        for tb in self._plugin_toolbars.values():
            self.addToolBar(Qt.ToolBarArea.TopToolBarArea, tb)
            tb.show()
        self.addToolBar(Qt.ToolBarArea.BottomToolBarArea, self.replay_bar)
        self._refresh_top_icons(force=True)
        self._sync_menu_states(force=True)
        self.toasts.push("Reset panel and toolbar layout to defaults")

    def save_window_layout(self: DashboardMainWindow) -> None:
        """Persist window geometry, QToolBar positions, and PySide6-QtAds dock layout."""
        if getattr(self.plan, "smoke_test", False):
            return
        updates: dict[str, str] = {}
        if hasattr(self, "dock_host"):
            with contextlib.suppress(RuntimeError, ValueError):
                layout_blob = self.dock_host.save_layout_state()
                if layout_blob and layout_blob != self.controller.settings.dock_layout_state:
                    updates["dock_layout_state"] = layout_blob
        with contextlib.suppress(RuntimeError):
            state_raw = bytes(self.saveState().data())
            state_b64 = base64.b64encode(state_raw).decode("ascii") if state_raw else ""
            if state_b64 and state_b64 != self.controller.settings.window_state:
                updates["window_state"] = state_b64
        with contextlib.suppress(RuntimeError):
            geom_raw = bytes(self.saveGeometry().data())
            geom_b64 = base64.b64encode(geom_raw).decode("ascii") if geom_raw else ""
            if geom_b64 and geom_b64 != self.controller.settings.window_geometry:
                updates["window_geometry"] = geom_b64
        if updates:
            with contextlib.suppress(OSError, RuntimeError):
                self.controller.store_settings(**updates)
                self.controller.flush_settings()

    def restore_saved_dock_layout(self: DashboardMainWindow) -> None:
        """Restore persisted window geometry, QToolBar state, and PySide6-QtAds layout."""
        geom_b64 = (self.controller.settings.window_geometry or "").strip()
        if geom_b64:
            with contextlib.suppress(ValueError, RuntimeError):
                self.restoreGeometry(QByteArray(base64.b64decode(geom_b64.encode("ascii"))))
        state_b64 = (self.controller.settings.window_state or "").strip()
        if state_b64:
            with contextlib.suppress(ValueError, RuntimeError):
                self.restoreState(QByteArray(base64.b64decode(state_b64.encode("ascii"))))
            if self.controller.player is None and not self._replay_bar_open:
                self.replay_bar.hide()
            self._sync_ext_toolbar_visibility()
        saved = self.controller.settings.dock_layout_state
        if saved:
            self.dock_host.restore_layout_state(saved)
        self._refresh_top_icons(force=True)
        self._sync_menu_states(force=True)

    def _hide_channel_catalog(self: DashboardMainWindow) -> None:
        self.dock_host.set_dock_visible("channels", visible=False)
        self._refresh_top_icons()

    def add_tabbar_tool_button(
        self: DashboardMainWindow, widget: QWidget, *, prepend: bool = True
    ) -> None:
        """Mount an extension dock toggle button into the right side of the tab bar."""
        self.tab_bar.add_tool_button(widget, prepend=prepend)

    def _current_menu_sig(self: DashboardMainWindow) -> tuple[object, ...]:
        demo_sig = (
            self.controller.available_demo_sources()
            if hasattr(self.controller, "available_demo_sources")
            else ()
        )
        return (
            demo_sig,
            tuple(
                (
                    c.menu_id,
                    c.title,
                    c.order,
                    c.parent_menu,
                    tuple(
                        (
                            i.item_id,
                            i.action_id,
                            i.label,
                            i.shortcut,
                            i.checkable,
                            i.order,
                            i.separator_before,
                            id(i.handler) if i.handler is not None else 0,
                        )
                        for i in c.items
                    ),
                )
                for c in self.menu_registry.menus()
            ),
        )

    def _build_menubar(self: DashboardMainWindow) -> None:
        build_window_menubar(self)
        self._last_plugin_menu_sig = self._current_menu_sig()
        if hasattr(self, "footer") and hasattr(self, "dock_host"):
            self._sync_menu_states(force=True)

    def _mount_menu_contribution(self: DashboardMainWindow, contrib: MenuContribution) -> None:
        mount_window_menu_contribution(self, contrib)

    def register_menu_contribution(self: DashboardMainWindow, contrib: MenuContribution) -> None:
        """Register and immediately mount an extension menu contribution."""
        self.menu_registry.register(contrib)
        self._build_menubar()

    def register_menu_state_listener(
        self: DashboardMainWindow, callback: Callable[[dict[str, QAction]], None]
    ) -> None:
        if callback not in self._menu_state_listeners:
            self._menu_state_listeners.append(callback)

    def unregister_menu_state_listener(
        self: DashboardMainWindow, callback: Callable[[dict[str, QAction]], None]
    ) -> None:
        if callback in self._menu_state_listeners:
            self._menu_state_listeners.remove(callback)

    def _install_shortcuts(self: DashboardMainWindow) -> None:
        def _bind(seq: str, fn: Callable[[], None]) -> None:
            sc = QShortcut(QKeySequence(seq), self)
            sc.setContext(Qt.ShortcutContext.WindowShortcut)
            sc.activated.connect(fn)

        _bind("M", self._shortcut_mark)
        _bind("Space", self._shortcut_space)
        _bind("I", self._shortcut_loop_in)
        _bind("O", self._shortcut_loop_out)
        _bind("Ctrl+Z", self._shortcut_rom_undo)
        _bind("Ctrl+Y", self._shortcut_rom_redo)
        _bind("Ctrl+Shift+Z", self._shortcut_rom_redo)
        _bind("Ctrl+W", self._shortcut_close_rom_widget)

        self._app_click_filter_installed: bool = False
        self.workspace_area.canvas.selection_changed.connect(self._on_canvas_selection_changed)

    def _on_canvas_selection_changed(self: DashboardMainWindow, selected_id: object) -> None:
        app = QApplication.instance()
        if app is None or self.closed:
            return
        want = selected_id is not None
        if want and not self._app_click_filter_installed:
            app.installEventFilter(self)
            self._app_click_filter_installed = True
        elif not want and self._app_click_filter_installed:
            app.removeEventFilter(self)
            self._app_click_filter_installed = False

    def _handle_click_outside_cards(self: DashboardMainWindow, obj: QWidget) -> None:
        if obj.window() is not self:
            return
        cursor: QWidget | None = obj
        while cursor is not None and cursor is not self:
            if isinstance(cursor, WidgetCardBase):
                return
            cursor = cursor.parentWidget()
        self.workspace_area.canvas.select_widget(None)

    def eventFilter(self: DashboardMainWindow, obj: QObject, event: QEvent) -> bool:
        ev_type = event.type()
        if obj is self.workspace_area:
            if ev_type in (QEvent.Type.Resize, QEvent.Type.Show) and self.fps_overlay.isVisible():
                self.fps_overlay.reposition()
            return False
        if (
            ev_type == QEvent.Type.MouseButtonPress
            and not self.closed
            and isinstance(obj, QWidget)
            and self.workspace_area.canvas.selected_widget_id is not None
        ):
            self._handle_click_outside_cards(obj)
        return super().eventFilter(obj, event)

    def _shortcut_close_rom_widget(self: DashboardMainWindow) -> None:
        if self._focus_in_text_input():
            return
        sel_id = self.workspace_area.canvas.selected_widget_id
        if sel_id is None or sel_id == "":
            return
        active = self._workspace.active_tab
        if active is None:
            return
        target = next((w for w in active.widgets if w.id == sel_id), None)
        if target is not None and target.type in QUICK_CLOSE_WIDGET_TYPES:
            self.remove_widget(sel_id, confirm=False)

    def _focus_in_text_input(self: DashboardMainWindow) -> bool:
        focus = QApplication.focusWidget()
        if isinstance(focus, QInputDialog):
            return True
        return focus is not None and (focus.inherits("QLineEdit") or focus.inherits("QTextEdit"))

    def _shortcut_rom_undo(self: DashboardMainWindow) -> None:
        if self._focus_in_text_input():
            return
        if self.rom_plugin is not None:
            self.rom_plugin.undo_edit()

    def _shortcut_rom_redo(self: DashboardMainWindow) -> None:
        if self._focus_in_text_input():
            return
        if self.rom_plugin is not None:
            self.rom_plugin.redo_edit()

    def _shortcut_mark(self: DashboardMainWindow) -> None:
        if not self._focus_in_text_input():
            self.mark_now()

    def _shortcut_space(self: DashboardMainWindow) -> None:
        if not self._focus_in_text_input() and self.controller.player is not None:
            self.controller.toggle_play()

    def _shortcut_loop_in(self: DashboardMainWindow) -> None:
        if not self._focus_in_text_input() and self.controller.player is not None:
            self.controller.toggle_loop_in()

    def _shortcut_loop_out(self: DashboardMainWindow) -> None:
        if not self._focus_in_text_input() and self.controller.player is not None:
            self.controller.toggle_loop_out()
